"""Owned PDF import -> revision/page citations -> actual editor/session fences."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import importlib
import os
from pathlib import Path
import sys
from threading import Event
from threading import current_thread
import time
import unittest
from unittest.mock import patch

from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.material_editor import MaterialEditor,MaterialEditCommand,MaterialEditAction,MaterialEditDenied
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.application.material_search import MaterialSearch
from backend.livecue.domain.materials import MaterialLibrary,MaterialDenied,TextFormat
from backend.livecue.providers.contracts import Cancellation,TranscriptEvent
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from pdf_synthetic import pdf,text
AUDITS=[]


@unittest.skipUnless(os.name=='nt' and (ROOT/'.venv-app/Lib/site-packages/pypdf').is_dir(),'Approved native PDF runtime')
class PdfMaterialsTests(unittest.TestCase):
    def setUp(self):
        self.library=MaterialLibrary();self.pool=ThreadPoolExecutor(3)
        self.addCleanup(self.pool.shutdown,wait=True);self.addCleanup(self.library.close)
        native=importlib.import_module('scripts.pdf_native_port')
        original=native.run_pdf
        def observe(*args,**kwargs):
            result=original(*args,**kwargs)
            if result.audit:AUDITS.append(dict(case=self._testMethodName,**result.audit))
            return result
        self.patcher=patch.object(native,'run_pdf',observe);self.patcher.start();self.addCleanup(self.patcher.stop)
        self.value=pdf([text('synthetic first'),None,text('synthetic third')],compress=True)
    def token(self):return Cancellation(time.monotonic()+8,time.monotonic)
    def put(self,value=None,**kwargs):
        return self.pool.submit(self.library.put_pdf,'synthetic-pdf',self.value if value is None else value,
            self.token(),title='Synthetic PDF',**kwargs).result(10)
    def test_raw_bytes_owned_import_preserves_format_title_hashes_and_origin(self):
        source=self.put()
        self.assertEqual(source.format,TextFormat.PDF);self.assertEqual(source.title,'Synthetic PDF')
        self.assertEqual(source.input_sha256,hashlib.sha256(self.value).hexdigest())
        self.assertEqual(source.pdf_origin.text,source.text)
        self.assertEqual(source.content_sha256,source.pdf_origin.content_sha256)
        self.assertIsNone(source.docx_origin);self.assertIsNone(source.pptx_origin)
        self.assertEqual(source.pdf_origin.pages[1].number,2)
        self.assertEqual(source.pdf_origin.pages[1].start,source.pdf_origin.pages[1].end)
    def test_generic_put_never_treats_pdf_as_utf8(self):
        count=len(AUDITS)
        with self.assertRaises(MaterialDenied):self.library.put('doc',TextFormat.PDF,b'synthetic')
        self.assertEqual(len(AUDITS),count)
    def test_import_in_ui_main_thread_is_rejected_before_native_start(self):
        count=len(AUDITS)
        with self.assertRaises(MaterialDenied):self.library.put_pdf('doc',self.value,self.token())
        self.assertEqual(len(AUDITS),count)
    def test_preconstructed_extraction_object_is_not_an_import(self):
        source=self.put();before=self.library._revision
        with self.assertRaises(MaterialDenied):self.put(source.pdf_origin,expected_revision=source.revision)
        self.assertEqual(self.library._revision,before)
    def test_error_empty_and_encrypted_imports_leave_library_unchanged(self):
        source=self.put();before=self.library._revision
        for value in (b'not-pdf',pdf([None]),pdf([text('synthetic')],encrypted=True)):
            with self.assertRaises(MaterialDenied):self.put(value,expected_revision=source.revision)
            self.assertIs(self.library.get(source.document_id),source)
            self.assertEqual(self.library._revision,before)
    def test_stale_and_invalid_revisions_are_rejected_without_new_child(self):
        source=self.put();count=len(AUDITS)
        for revision in (None,True,source.revision+1):
            with self.assertRaises(MaterialDenied):self.put(expected_revision=revision)
        self.assertEqual(len(AUDITS),count)
    def test_reimport_same_bytes_replaces_revision_and_invalidates_citation(self):
        source=self.put();citation=self.library.cite(source.document_id,source.revision,0,9)
        updated=self.put(expected_revision=source.revision)
        self.assertEqual(updated.content_sha256,source.content_sha256)
        self.assertGreater(updated.revision,source.revision)
        with self.assertRaises(MaterialDenied):self.library.validate_citation(citation)
    def test_delete_recreate_rejects_old_revision_even_for_same_bytes(self):
        source=self.put();citation=self.library.cite(source.document_id,source.revision,0,9)
        self.library.delete(source.document_id,expected_revision=source.revision)
        recreated=self.put()
        self.assertGreater(recreated.revision,source.revision)
        with self.assertRaises(MaterialDenied):self.library.locate_pdf(citation)
    def test_cross_page_quote_maps_only_real_pages_and_exact_page_offsets(self):
        source=self.put();citation=self.library.cite(source.document_id,source.revision,2,len(source.text)-2)
        locations=self.library.locate_pdf(citation)
        self.assertEqual([p.page_number for p in locations],[1,3])
        self.assertEqual(locations[0].page_start,2)
        for loc in locations:
            page=source.pdf_origin.pages[loc.page_number-1]
            self.assertEqual(source.text[loc.start:loc.end],source.text[page.start+loc.page_start:page.start+loc.page_end])
            self.assertEqual(loc.input_sha256,source.input_sha256)
        self.assertTrue(self.library.validate_pdf_locations(citation,locations))
    def test_forged_page_range_hash_number_and_boolean_are_rejected(self):
        source=self.put();citation=self.library.cite(source.document_id,source.revision,0,9)
        locations=self.library.locate_pdf(citation)
        for kwargs in ({'page_number':True},{'page_number':3},{'start':1},{'page_end':99},
                       {'input_sha256':'0'*64},{'parser_version':'future'},{'revision':source.revision+1}):
            with self.assertRaises(MaterialDenied):self.library.validate_pdf_locations(citation,(replace(locations[0],**kwargs),))
        with self.assertRaises(MaterialDenied):self.library.locate_pdf(replace(citation,quote='forged'))
    def test_search_is_explicit_current_selection_and_preserves_original_kind(self):
        source=self.put();search=MaterialSearch(self.library)
        candidates=search.search('synthetic third',((source.document_id,source.revision),))
        self.assertTrue(candidates)
        self.assertTrue(self.library.locate_pdf(candidates[0].citation))
        self.put(expected_revision=source.revision)
        with self.assertRaises(MaterialDenied):search.validate(candidates[0])
    def test_fork_shares_immutable_origin_but_isolates_revision_and_deletion(self):
        source=self.put();fork=self.library.fork_in_memory()
        try:
            self.assertIs(fork.get(source.document_id).pdf_origin,source.pdf_origin)
            fork.delete(source.document_id,expected_revision=source.revision)
            self.assertIs(self.library.get(source.document_id),source)
        finally:fork.close()
    def test_generic_save_cannot_downgrade_pdf_origin_to_direct(self):
        source=self.put()
        with self.assertRaises(MaterialDenied):self.library.put(source.document_id,TextFormat.DIRECT,'synthetic',expected_revision=source.revision)
        self.assertIs(self.library.get(source.document_id),source)
    def test_legacy_helpers_cannot_silently_drop_pdf_origin(self):
        from backend.livecue.application.pptx_reference import current_reference_origins
        from backend.livecue.application.docx_reference import current_docx_origin
        source=self.put();citation=self.library.cite(source.document_id,source.revision,0,9)
        for call in (current_reference_origins,current_docx_origin):
            with self.assertRaises(ValueError):call(self.library,citation)
    def test_tool_and_package_entry_points_share_exactly_one_slot(self):
        import pdf_transport_probe as tool
        package=importlib.import_module('scripts.pdf_transport_probe')
        self.assertIs(tool._SINGLE,package._SINGLE)
        count=len(AUDITS);tool._SINGLE.acquire()
        try:
            with self.assertRaises(MaterialDenied):self.put()
        finally:tool._SINGLE.release()
        # Busy results contain no native audit or new child.
        self.assertEqual(len(AUDITS),count)


@unittest.skipUnless(os.name=='nt' and (ROOT/'.venv-app/Lib/site-packages/pypdf').is_dir(),'Approved native PDF runtime')
class PdfEditorTests(unittest.TestCase):
    def setUp(self):
        def unavailable(*args,**kwargs):raise AssertionError('No provider calls')
        self.session=EngineSession('synthetic-pdf-editor',SimulationRegistry())
        self.flow=MaterialPresentation(self.session,encoder=unavailable,validator=unavailable)
        self.editor=MaterialEditor(self.flow);self.pool=ThreadPoolExecutor(2)
        self.addCleanup(self.pool.shutdown,wait=True);self.addCleanup(self.flow.close)
        self.value=pdf([text('synthetic editor PDF')])
    def token(self):return Cancellation(time.monotonic()+8,time.monotonic)
    def command(self,revision=None,value=None):
        return MaterialEditCommand(MaterialEditAction.PUT,'synthetic-doc',revision,TextFormat.PDF,
            self.value if value is None else value,'Synthetic PDF')
    def apply(self,command,**kwargs):
        return self.pool.submit(self.editor.apply,command,kwargs.pop('expected',self.session.snapshot()),
            kwargs.pop('cancellation',self.token()),user_confirmed=True,**kwargs)
    def test_import_selection_replace_and_delete_use_current_revisions(self):
        before=self.session.snapshot();view=self.apply(self.command()).result(10)
        source=view.items[0].source
        self.assertEqual(source.format,TextFormat.PDF);self.assertEqual(view.selection,())
        self.assertEqual(view.expected.context_revision,before.context_revision+1)
        selected=self.apply(MaterialEditCommand(MaterialEditAction.SELECT,selection=((source.document_id,source.revision),))).result(3)
        self.assertTrue(selected.items[0].selected)
        updated=self.apply(self.command(source.revision)).result(10)
        self.assertEqual(updated.selection,())
        new=updated.items[0].source
        deleted=self.apply(MaterialEditCommand(MaterialEditAction.DELETE,new.document_id,new.revision)).result(3)
        self.assertEqual(deleted.items,())
    def test_invalid_empty_and_unconfirmed_imports_do_not_touch_context(self):
        state=self.session.snapshot()
        for value in (b'not-pdf',pdf([None])):
            with self.assertRaises(MaterialEditDenied):self.apply(self.command(value=value)).result(10)
        with self.assertRaises(MaterialEditDenied):
            self.pool.submit(self.editor.apply,self.command(),state,self.token()).result(3)
        self.assertEqual(self.session.snapshot(),state);self.assertEqual(self.editor.snapshot().items,())
    def test_cancel_after_staged_library_commit_keeps_original_library(self):
        token=self.token();state=self.session.snapshot();original=MaterialLibrary.put_pdf
        def put(*args,**kwargs):
            result=original(*args,**kwargs);token.cancel();return result
        with patch.object(MaterialLibrary,'put_pdf',put):
            with self.assertRaises(MaterialEditDenied):self.apply(self.command(),cancellation=token).result(10)
        self.assertEqual(self.session.snapshot(),state);self.assertEqual(self.editor.snapshot().items,())
    def test_stop_or_context_change_during_owned_child_cancels_final_registration(self):
        native_job=importlib.import_module('scripts.pdf_resource_job')
        native_port=importlib.import_module('scripts.pdf_native_port')
        from scripts.windows_process_identity import process_identity
        for change in ('context','stop'):
            entered=Event();identities=[];rows=[]
            original_attach=native_job.WindowsPdfJob.attach;original_run=native_port.run_pdf
            def attach(job,process):
                identity=original_attach(job,process);identities.append(identity);entered.set();return identity
            def run(*args,**kwargs):
                result=original_run(*args,**kwargs);rows.append(result.audit);return result
            with patch.object(native_job.WindowsPdfJob,'attach',attach),patch.object(native_port,'run_pdf',run):
                future=self.apply(self.command())
                self.assertTrue(entered.wait(3))
                identity=process_identity(identities[0]['pid'])
                self.assertTrue(identity['running']);self.assertEqual(identity['process_created_100ns'],identities[0]['process_created_100ns'])
                state=self.session.snapshot()
                if change=='context':self.session.update_context(expected_revision=state.context_revision)
                else:self.session.stop()
                with self.assertRaises(MaterialEditDenied):future.result(10)
            self.assertTrue(rows[0]['cleanup_verified']);self.assertEqual(rows[0]['final_accounting']['active'],0)
            AUDITS.append(dict(case=self._testMethodName+'-'+change,**rows[0]))
            if change=='context':self.assertEqual(self.editor.snapshot().items,())


@unittest.skipUnless(os.name=='nt' and (ROOT/'.venv-app/Lib/site-packages/pypdf').is_dir(),'Approved native PDF runtime')
class DesktopPdfTests(unittest.TestCase):
    import test_desktop_materials as _fixtures
    setUp=_fixtures.DesktopMaterialTests.setUp
    cleanup=_fixtures.DesktopMaterialTests.cleanup
    until=_fixtures.DesktopMaterialTests.until
    start=_fixtures.DesktopMaterialTests.start
    post=_fixtures.DesktopMaterialTests.post
    outcome=_fixtures.DesktopMaterialTests.outcome
    def command(self):
        return MaterialEditCommand(MaterialEditAction.PUT,'synthetic-worker-pdf',None,TextFormat.PDF,
            pdf([text('synthetic desktop PDF')]),'Synthetic PDF')
    def test_actual_desktop_worker_owns_native_pdf_import(self):
        self.start();owner=current_thread();threads=[]
        from backend.livecue.ingestion.pdf import parse_pdf
        def parse(*args):threads.append(current_thread());return parse_pdf(*args)
        with patch('backend.livecue.ingestion.pdf.parse_pdf',parse):result=self.outcome(self.post(self.command()))
        self.assertEqual(result.status,'completed')
        self.assertTrue(threads);self.assertTrue(all(t is self.controller._thread and t is not owner for t in threads))
        view=self.until(lambda:self.controller.read().materials)
        self.assertEqual(view.items[0].source.format,TextFormat.PDF)
        self.assertTrue(view.items[0].source.pdf_origin.pages)
    def test_worker_stop_cancels_owned_pdf_and_publishes_no_source(self):
        from backend.livecue.application.engine_session import SessionControl
        native_job=importlib.import_module('scripts.pdf_resource_job')
        native_port=importlib.import_module('scripts.pdf_native_port')
        entered=Event();release=Event();rows=[]
        original_attach=native_job.WindowsPdfJob.attach;original_run=native_port.run_pdf
        def attach(job,process):
            result=original_attach(job,process);entered.set()
            if not release.wait(2):raise AssertionError('Synthetic gate not released')
            return result
        def run(*args,**kwargs):
            result=original_run(*args,**kwargs);rows.append(result.audit);return result
        self.start();old=self.flow._library
        with patch.object(native_job.WindowsPdfJob,'attach',attach),patch.object(native_port,'run_pdf',run):
            ticket=self.post(self.command())
            try:
                self.assertTrue(entered.wait(2));self.controller.post(SessionControl.STOP,user_confirmed=True)
            finally:release.set()
            self.assertNotEqual(self.outcome(ticket).status,'completed')
        self.assertFalse(old._documents);self.assertTrue(rows[0]['cleanup_verified'])
        AUDITS.append(dict(case=self._testMethodName,**rows[0]))
