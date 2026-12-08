from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from pathlib import Path
from threading import Event,current_thread
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from backend.livecue.application.engine_session import EngineSession,SimulationRegistry,SessionControl
from backend.livecue.application.material_presentation import MaterialPresentation,PresentationDenied
from backend.livecue.application.material_editor import MaterialEditor,MaterialEditAction,MaterialEditCommand,MaterialEditDenied
from backend.livecue.application.material_edit_channel import MaterialFileImport,load_import,validate_import
from backend.livecue.application.desktop_controller import DesktopController,WorkerPhase
from backend.livecue.domain.materials import TextFormat,MaterialLibrary
from backend.livecue.providers.contracts import Cancellation


class DesktopMaterialTests(unittest.TestCase):
    def setUp(self):
        def unavailable(*a,**kw):raise PresentationDenied('No provider')
        self.session=EngineSession('synthetic-desktop-materials',SimulationRegistry())
        self.flow=MaterialPresentation(self.session,encoder=unavailable,validator=unavailable)
        self.editor=MaterialEditor(self.flow)
        self.controller=DesktopController(self.session,publish_interval=.05,material_editor=self.editor)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.session.stop()
        if self.controller._thread is not None:
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.assertTrue(pool.submit(self.controller.wait_stopped,3).result(4))
        self.flow.close()

    def until(self,predicate):
        deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            if value:=predicate():return value
            time.sleep(.002)
        self.fail('Synthetic material worker timeout')

    def start(self):
        self.controller.start();return self.until(lambda:self.controller.read().materials)

    def command(self,text='synthetic material'):
        return MaterialEditCommand(MaterialEditAction.PUT,'synthetic-doc',None,TextFormat.DIRECT,text,'Synthetic title')

    def post(self,command=None):
        return self.controller.post_material(command or self.command(),self.controller.read().status.expected,user_confirmed=True)

    def outcome(self,ticket):
        values=[]
        def find():
            values.extend(self.controller.drain_material_results())
            return next((r for r in values if r.ticket==ticket),None)
        return self.until(find)

    def test_no_implicit_work_and_cached_reads_never_touch_backend(self):
        self.assertIsNone(self.controller.read().materials)
        self.start();owner=current_thread();snapshot=self.editor.snapshot
        def checked():
            self.assertIsNot(current_thread(),owner);return snapshot()
        with patch.object(self.editor,'snapshot',side_effect=checked):
            for _ in range(100):self.assertIsNotNone(self.controller.read().materials)

    def test_parse_and_commit_on_existing_worker_with_metadata_only_outcome(self):
        self.start();owner=current_thread();parse=MaterialLibrary._parse;threads=[]
        def checked(*args):threads.append(current_thread());return parse(*args)
        with patch.object(MaterialLibrary,'_parse',checked):
            ticket=self.post();result=self.outcome(ticket)
        self.assertEqual(result.status,'completed');self.assertNotIn('synthetic material',repr(result))
        self.assertTrue(threads);self.assertTrue(all(t is self.controller._thread and t is not owner for t in threads))
        view=self.until(lambda:self.controller.read().materials)
        self.assertEqual(view.items[0].source.text,'synthetic material')
        self.assertTrue(view.expected.paused)

    def test_stale_command_and_missing_confirmation_denied(self):
        self.start();old=self.controller.read().status.expected
        ticket=self.post();self.outcome(ticket);self.until(lambda:self.controller.read().materials)
        with self.assertRaises(ValueError):self.controller.post_material(self.command(),old,user_confirmed=True)
        with self.assertRaises(ValueError):self.controller.post_material(self.command(),self.controller.read().status.expected)

    def test_cancel_and_stop_discard_active_parse_without_blocking_gui(self):
        for stop in (False,True):
            if stop and self.controller.read().worker_phase is WorkerPhase.NEW:self.start()
            elif self.controller.read().worker_phase is WorkerPhase.NEW:self.start()
            entered=Event();release=Event();parse=MaterialLibrary._parse
            def blocked(*args):entered.set();release.wait(2);return parse(*args)
            with patch.object(MaterialLibrary,'_parse',blocked):
                ticket=self.post()
                try:
                    self.assertTrue(entered.wait(1));start=time.monotonic()
                    if stop:self.controller.post(SessionControl.STOP,user_confirmed=True)
                    else:self.controller.cancel_material_edits()
                    self.assertLess(time.monotonic()-start,.2)
                finally:release.set()
                self.assertNotEqual(self.outcome(ticket).status,'completed')
            if not stop:self.until(lambda:self.controller.read().materials)
        self.until(lambda:self.controller.read().worker_phase is WorkerPhase.EXITED)
        self.assertTrue(self.controller.read().material_cleanup_confirmed)
        self.assertIsNone(self.controller.read().materials)

    def test_two_pending_limit_and_control_cancels_queued_body(self):
        self.start();entered=Event();release=Event();parse=MaterialLibrary._parse
        def blocked(*args):entered.set();release.wait(2);return parse(*args)
        with patch.object(MaterialLibrary,'_parse',blocked):
            self.post()
            try:
                self.assertTrue(entered.wait(1))
                self.post(replace(self.command(),document_id='doc-2'))
                self.post(replace(self.command(),document_id='doc-3'))
                with self.assertRaises(ValueError):self.post(replace(self.command(),document_id='doc-4'))
                self.controller.post(SessionControl.PAUSE,user_confirmed=True)
            finally:release.set()
        self.until(lambda:self.controller.read().materials)
        self.assertFalse(self.controller.read().materials.items)

    def test_uncollected_records_limit_is_eight(self):
        self.start()
        for i in range(8):
            self.post(self.command(''))
            self.until(lambda:len(self.controller._materials._results)==i+1)
        with self.assertRaises(ValueError):self.post(self.command(''))
        self.assertEqual(len(self.controller.drain_material_results()),8)

    @unittest.skipUnless(os.name=='nt','Windows local file import')
    def test_worker_imports_only_synthetic_temp_txt_and_md_and_keeps_original(self):
        work=(Path(__file__).resolve().parents[1]/'.work').resolve()
        temporary=tempfile.TemporaryDirectory(prefix='livecue-material-test-',dir=work)
        directory=Path(temporary.name).resolve()
        try:
            self.start()
            for i,suffix in enumerate(('.txt','.md')):
                path=directory/('synthetic'+suffix);raw=b'\xef\xbb\xbf# Synthetic\r\nNo links fetched'
                path.write_bytes(raw)
                ticket=self.post(MaterialFileImport('file-'+str(i),str(path),'Synthetic '+suffix))
                self.assertEqual(self.outcome(ticket).status,'completed')
                self.until(lambda:self.controller.read().materials)
                self.assertEqual(path.read_bytes(),raw)
            self.assertEqual(len(self.controller.read().materials.items),2)
        finally:
            assert directory.parent==work and directory.name.startswith('livecue-material-test-')
            temporary.cleanup()

    def test_network_device_and_other_formats_denied_before_file_io(self):
        paths=[r'\\server\share\a.txt',r'\\?\C:\a.txt',r'\\.\COM1.txt',r'C:\a.exe',r'relative.txt',r'C:\a.txt:secret',r'C:\folder\..\a.txt']
        for path in paths:
            with self.assertRaises(MaterialEditDenied):validate_import(MaterialFileImport('doc',path,'Synthetic'))
        with patch.object(Path,'open',side_effect=AssertionError):
            validate_import(MaterialFileImport('doc',r'C:\synthetic.pdf','Synthetic PDF'))
        if os.name=='nt':
            token=Cancellation(time.monotonic()+1,time.monotonic)
            with patch.object(Path,'lstat',side_effect=AssertionError):
                with self.assertRaises(MaterialEditDenied):load_import(MaterialFileImport('doc',r'C:\NUL.txt','Synthetic'),token)

    @unittest.skipUnless(os.name=='nt','Windows reparse flag')
    def test_reparse_flag_is_denied_before_open(self):
        token=Cancellation(time.monotonic()+1,time.monotonic)
        with patch.object(Path,'lstat',return_value=SimpleNamespace(st_file_attributes=1024)),patch.object(Path,'open',side_effect=AssertionError):
            with self.assertRaises(MaterialEditDenied):load_import(MaterialFileImport('doc',r'C:\synthetic.txt','Synthetic'),token)


if __name__=='__main__':unittest.main()
