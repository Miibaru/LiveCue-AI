"""Synthetic DOCX through actual isolated editor/session commit fences."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event,current_thread
import unittest
from unittest.mock import patch
import test_material_editor as fixtures
import test_desktop_materials as desktop_fixtures
from test_docx_ingestion import package,paragraph
from backend.livecue.domain.materials import TextFormat,MaterialDenied,MaterialLibrary
from backend.livecue.application.material_editor import MaterialEditor,MaterialEditCommand,MaterialEditAction,MaterialEditDenied
from backend.livecue.application.engine_session import SessionControl
from backend.livecue.application.material_presentation import PresentationDenied
from backend.livecue.ingestion.docx import parse_docx


class DocxEditorTests(unittest.TestCase):
    setUp=fixtures.MaterialEditorTests.setUp
    token=fixtures.MaterialEditorTests.token
    put=fixtures.MaterialEditorTests.put
    apply=fixtures.MaterialEditorTests.apply
    def command(self,revision=None):return self.put(package(paragraph('synthetic docx source')),format=TextFormat.DOCX,revision=revision)
    def test_docx_staged_commit_preserves_origin_and_increments_context(self):
        before=self.session.snapshot();view=self.apply(self.command());s=view.items[0].source
        self.assertIs(s.format,TextFormat.DOCX);self.assertEqual(view.selection,())
        self.assertEqual(view.expected.context_revision,before.context_revision+1)
        c=self.flow._library.cite(s.document_id,s.revision,0,9);self.assertTrue(self.flow._library.locate_docx(c))
    def test_replacement_removes_selected_old_revision(self):
        source=self.apply(self.command()).items[0].source
        self.apply(MaterialEditCommand(MaterialEditAction.SELECT,selection=((source.document_id,source.revision),)))
        c=self.flow._library.cite(source.document_id,source.revision,0,9)
        view=self.apply(self.command(source.revision));self.assertEqual(view.selection,())
        with self.assertRaises(MaterialDenied):self.flow._library.locate_docx(c)
    def test_cancel_after_parser_preserves_workflow_context_and_library(self):
        before=self.editor.snapshot();lib=self.flow._library;token=self.token()
        def cancelled(raw,cancellation):
            result=parse_docx(raw,cancellation);cancellation.cancel();return result
        with patch('backend.livecue.ingestion.docx.parse_docx',side_effect=cancelled):
            with self.assertRaises(MaterialEditDenied):self.apply(self.command(),cancellation=token)
        self.assertIs(self.flow._library,lib);self.assertEqual(self.editor.snapshot(),before)
    def test_session_change_during_parse_discards_staged_docx(self):
        lib=self.flow._library
        def changed(raw,cancellation):
            result=parse_docx(raw,cancellation);self.session.resume();return result
        with patch('backend.livecue.ingestion.docx.parse_docx',side_effect=changed):
            with self.assertRaises(MaterialEditDenied):self.apply(self.command())
        self.assertIs(self.flow._library,lib);self.assertFalse(self.editor.snapshot().items)

    def race(self,mutation):
        entered=Event();release=Event();old=self.flow._library;expected=self.session.snapshot()
        def blocked(raw,cancellation):
            entered.set()
            if not release.wait(2):raise AssertionError('Synthetic release missing')
            return parse_docx(raw,cancellation)
        with ThreadPoolExecutor(max_workers=1) as pool,patch('backend.livecue.ingestion.docx.parse_docx',side_effect=blocked):
            future=pool.submit(self.apply,self.command(),expected=expected)
            try:self.assertTrue(entered.wait(1));mutation()
            finally:release.set()
            with self.assertRaises(MaterialEditDenied):future.result(2)
        self.assertIs(self.flow._library,old)
    def test_real_stop_while_docx_parse_blocked_discards_stage(self):
        self.race(self.session.stop);self.assertFalse(self.flow._library._documents)
    def test_concurrent_context_change_preserves_existing_material(self):
        source=self.apply(self.put()).items[0].source
        self.race(lambda:self.flow.select_materials(((source.document_id,source.revision),),user_confirmed=True))
        self.assertTrue(self.editor.snapshot().items[0].selected)
        self.assertEqual(len(self.editor.snapshot().items),1)
    def test_cancel_after_staged_library_commit_before_final_swap(self):
        token=self.token();before=self.editor.snapshot();old=self.flow._library;put=MaterialLibrary.put_docx
        def cancelled(library,*args,**kwargs):
            result=put(library,*args,**kwargs);token.cancel();return result
        with patch.object(MaterialLibrary,'put_docx',cancelled):
            with self.assertRaises(MaterialEditDenied):self.apply(self.command(),cancellation=token)
        self.assertIs(self.flow._library,old);self.assertEqual(self.editor.snapshot(),before)
    def test_docx_edit_invalidates_actual_draft_and_pending_generation(self):
        import test_material_presentation as presentation_fixtures
        fx=presentation_fixtures.MaterialPresentationTests();fx.setUp()
        try:
            source=fx.seed();issued=fx.ticket();self.assertEqual(fx.flow.run(issued,fx.token()).status,'completed')
            waiting=fx.ticket('waiting-docx-replacement');calls=fx.provider.calls;editor=MaterialEditor(fx.flow)
            command=self.put(package(paragraph('합성 배터리 충전 자료')),document_id=source.document_id,
                revision=source.revision,format=TextFormat.DOCX)
            view=editor.apply(command,fx.session.snapshot(),fx.token(),user_confirmed=True)
            self.assertEqual(fx.flow.drafts(),());self.assertFalse(view.selection)
            self.assertTrue(view.expected.paused);self.assertIs(view.items[0].source.format,TextFormat.DOCX)
            with self.assertRaises(PresentationDenied):fx.flow.run(waiting,fx.token())
            self.assertEqual(fx.provider.calls,calls)
        finally:fx.tearDown();fx.doCleanups()


class DesktopDocxEditorTests(unittest.TestCase):
    setUp=desktop_fixtures.DesktopMaterialTests.setUp
    cleanup=desktop_fixtures.DesktopMaterialTests.cleanup
    until=desktop_fixtures.DesktopMaterialTests.until
    start=desktop_fixtures.DesktopMaterialTests.start
    post=desktop_fixtures.DesktopMaterialTests.post
    outcome=desktop_fixtures.DesktopMaterialTests.outcome
    def command(self):return MaterialEditCommand(MaterialEditAction.PUT,'synthetic-docx',None,TextFormat.DOCX,
        package(paragraph('synthetic docx worker source')),'Synthetic DOCX')
    def test_actual_desktop_worker_owns_docx_parse(self):
        self.start();owner=current_thread();threads=[]
        def checked(raw,cancellation):threads.append(current_thread());return parse_docx(raw,cancellation)
        with patch('backend.livecue.ingestion.docx.parse_docx',side_effect=checked):
            result=self.outcome(self.post(self.command()))
        self.assertEqual(result.status,'completed');self.assertTrue(threads)
        self.assertTrue(all(t is self.controller._thread and t is not owner for t in threads))
        view=self.until(lambda:self.controller.read().materials)
        self.assertIs(view.items[0].source.format,TextFormat.DOCX)
        self.assertTrue(view.items[0].source.docx_origin.blocks)
    def test_actual_stop_cancels_blocked_docx_without_source_publication(self):
        self.start();entered=Event();release=Event();old=self.flow._library
        def blocked(raw,cancellation):
            entered.set()
            if not release.wait(2):raise AssertionError('Synthetic release missing')
            return parse_docx(raw,cancellation)
        with patch('backend.livecue.ingestion.docx.parse_docx',side_effect=blocked):
            ticket=self.post(self.command())
            try:self.assertTrue(entered.wait(1));self.controller.post(SessionControl.STOP,user_confirmed=True)
            finally:release.set()
            self.assertNotEqual(self.outcome(ticket).status,'completed')
        self.assertFalse(old._documents)
