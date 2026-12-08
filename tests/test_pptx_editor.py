"""PPTX atomic pair through actual editor/session and bounded desktop worker."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event,current_thread
import unittest
from unittest.mock import patch

import test_material_editor as fixtures
import test_desktop_materials as desktop_fixtures
import test_material_presentation as presentation_fixtures
from test_pptx_materials import raw_deck
from test_pptx_ingestion import package,shape
from backend.livecue.ingestion.pptx import parse_pptx
from backend.livecue.domain.materials import MaterialLibrary,TextFormat
from backend.livecue.application.material_editor import (MaterialEditCommand,MaterialEditAction,
    MaterialEditor,MaterialEditDenied,PptxMaterialCommand,PptxMaterialAction,validate_material_command)
from backend.livecue.application.engine_session import SessionControl
from backend.livecue.application.material_presentation import PresentationDenied
from backend.livecue.application.presentation_contract import request_for
from backend.livecue.application.docx_reference import current_docx_origin
from backend.livecue.application.presentation_cards import PresentationCardProjector,PresentationCardDenied
from backend.livecue.application.material_archive import MaterialDraftArchive


def command(**kw):return PptxMaterialCommand(PptxMaterialAction.IMPORT,'deck',kw.pop('value',raw_deck()),
    kw.pop('streams',('slide','notes')),kw.pop('expected_import_revision',None),'Synthetic deck',**kw)


class PptxEditorTests(unittest.TestCase):
    setUp=fixtures.MaterialEditorTests.setUp
    token=fixtures.MaterialEditorTests.token
    apply=fixtures.MaterialEditorTests.apply
    def test_atomic_registration_has_no_implicit_selection_and_one_context_change(self):
        before=self.session.snapshot();view=self.apply(command())
        self.assertEqual(len(view.items),2);self.assertEqual(len(view.pptx_assets),1)
        self.assertEqual(view.expected.context_revision,before.context_revision+1);self.assertEqual(view.selection,())
    def test_body_and_notes_can_be_selected_independently_then_pair_replace_clears_both(self):
        view=self.apply(command());receipt=view.pptx_assets[0]
        for item in view.items:
            selected=((item.source.document_id,item.source.revision),)
            self.assertEqual(self.apply(MaterialEditCommand(MaterialEditAction.SELECT,selection=selected)).selection,selected)
        both=tuple((i.source.document_id,i.source.revision) for i in view.items)
        self.apply(MaterialEditCommand(MaterialEditAction.SELECT,selection=both))
        new=self.apply(command(expected_import_revision=receipt.import_revision))
        self.assertEqual(new.selection,());self.assertTrue(all(not i.selected for i in new.items))
    def test_asset_delete_removes_selected_streams_in_single_swap(self):
        view=self.apply(command());both=tuple((i.source.document_id,i.source.revision) for i in view.items)
        before=self.apply(MaterialEditCommand(MaterialEditAction.SELECT,selection=both))
        after=self.apply(PptxMaterialCommand(PptxMaterialAction.DELETE,'deck',expected_import_revision=view.pptx_assets[0].import_revision))
        self.assertFalse(after.items);self.assertFalse(after.pptx_assets);self.assertFalse(after.selection)
        self.assertEqual(after.expected.context_revision,before.expected.context_revision+1)
    def test_admission_rejects_implicit_notes_generic_pptx_and_invalid_delete(self):
        for cmd in (replace(command(),streams=()),replace(command(),title=None),
                PptxMaterialCommand(PptxMaterialAction.DELETE,'deck'),
                MaterialEditCommand(MaterialEditAction.PUT,'deck',format=TextFormat.PPTX,value=raw_deck(),title='Synthetic')):
            with self.assertRaises(MaterialEditDenied):validate_material_command(cmd)
    def test_final_cancellation_after_staged_pair_commit_discards_entire_library(self):
        old=self.flow._library;before=self.editor.snapshot();token=self.token();original=MaterialLibrary.put_pptx
        def cancelled(lib,*a,**kw):r=original(lib,*a,**kw);token.cancel();return r
        with patch.object(MaterialLibrary,'put_pptx',cancelled):
            with self.assertRaises(MaterialEditDenied):self.apply(command(),cancellation=token)
        self.assertIs(self.flow._library,old);self.assertEqual(self.editor.snapshot(),before)
    def test_real_stop_during_parse_discards_pair(self):
        entered=Event();release=Event();old=self.flow._library
        def blocked(*a,**kw):
            entered.set()
            if not release.wait(2):raise AssertionError('Synthetic release missing')
            return parse_pptx(*a,**kw)
        with ThreadPoolExecutor(max_workers=1) as pool,patch('backend.livecue.ingestion.pptx.parse_pptx',side_effect=blocked):
            future=pool.submit(self.apply,command())
            try:self.assertTrue(entered.wait(1));self.session.stop()
            finally:release.set()
            with self.assertRaises(MaterialEditDenied):future.result(2)
        self.assertIs(self.flow._library,old);self.assertFalse(old._documents)
    def test_context_race_after_parse_preserves_preexisting_library(self):
        old=self.flow._library
        def changed(*a,**kw):r=parse_pptx(*a,**kw);self.session.resume();return r
        with patch('backend.livecue.ingestion.pptx.parse_pptx',side_effect=changed):
            with self.assertRaises(MaterialEditDenied):self.apply(command())
        self.assertIs(self.flow._library,old)


class PptxGroundingTests(unittest.TestCase):
    setup_flow=presentation_fixtures.MaterialPresentationTests.setup_flow
    setUp=presentation_fixtures.MaterialPresentationTests.setUp
    tearDown=presentation_fixtures.MaterialPresentationTests.tearDown
    token=presentation_fixtures.MaterialPresentationTests.token
    ticket=presentation_fixtures.MaterialPresentationTests.ticket
    def seed(self,streams=('slide','notes')):
        presentation_fixtures.MaterialPresentationTests.seed(self)
        self.editor=MaterialEditor(self.flow)
        raw=package([shape(2,'합성 본문 배터리 충전 조건')],notes={0:shape(3,'합성 노트 배터리 충전 30분',placeholder='body')})
        view=self.editor.apply(command(value=raw,streams=streams),self.session.snapshot(),self.token(),user_confirmed=True)
        return tuple(i.source for i in view.items if i.source.format is TextFormat.PPTX)
    def select(self,sources):self.flow.select_materials(tuple((s.document_id,s.revision) for s in sources),user_confirmed=True)
    def test_unselected_notes_never_enter_real_synthetic_request(self):
        slide,notes=self.seed();self.select((slide,));ticket=self.ticket();request,sources=request_for(ticket)
        refs=[s for s in sources if s.kind=='reference']
        self.assertTrue(refs);self.assertTrue(all(s.locator.endswith(';pptx:slide') for s in refs))
        self.assertNotIn('합성 노트',self.flow._encode(ticket).__repr__())
        self.assertEqual(self.flow.run(ticket,self.token()).status,'completed')
    def test_notes_request_has_explicit_stream_and_current_original_location(self):
        slide,notes=self.seed();self.select((notes,));ticket=self.ticket();request,sources=request_for(ticket)
        self.assertTrue(all(s.locator.endswith(';pptx:notes') for s in sources if s.kind=='reference'))
        self.assertEqual(self.flow.run(ticket,self.token()).status,'completed')
        draft,=self.flow.drafts();self.assertTrue(draft.reference_spans)
        for sid,c in draft.reference_spans:
            locations=self.flow._library.locate_pptx(c);self.assertEqual(locations[0].stream,'notes')
            with self.assertRaises(ValueError):current_docx_origin(self.flow._library,c)
        card=PresentationCardProjector(self.flow).project(draft,self.token())
        self.assertEqual(card.reference_evidence[0].pptx_origin.stream,'notes')
        self.assertIn('livecue.review-draft.v4',MaterialDraftArchive._payload(ticket,draft,self.flow._library).body)
    def test_notes_deselection_revokes_pending_generation_without_provider_call(self):
        slide,notes=self.seed();self.select((slide,notes));waiting=self.ticket();calls=self.provider.calls
        self.select((slide,))
        with self.assertRaises(PresentationDenied):self.flow.run(waiting,self.token())
        self.assertEqual(self.provider.calls,calls)
    def test_deselection_and_replacement_invalidate_actual_ticket_and_draft(self):
        slide,notes=self.seed();self.select((notes,));self.flow.run(self.ticket(),self.token())
        waiting=self.ticket('pending');calls=self.provider.calls
        receipt=self.flow._library.get_pptx_asset('deck')
        self.editor.apply(command(expected_import_revision=receipt.import_revision),self.session.snapshot(),self.token(),user_confirmed=True)
        self.assertFalse(self.flow.drafts());self.assertEqual(self.flow._selection,())
        with self.assertRaises(PresentationDenied):self.flow.run(waiting,self.token())
        self.assertEqual(self.provider.calls,calls)


class DesktopPptxEditorTests(unittest.TestCase):
    setUp=desktop_fixtures.DesktopMaterialTests.setUp
    cleanup=desktop_fixtures.DesktopMaterialTests.cleanup
    until=desktop_fixtures.DesktopMaterialTests.until
    start=desktop_fixtures.DesktopMaterialTests.start
    post=desktop_fixtures.DesktopMaterialTests.post
    outcome=desktop_fixtures.DesktopMaterialTests.outcome
    def test_actual_worker_owns_single_parse_and_publishes_complete_pair(self):
        self.start();owner=current_thread();threads=[]
        def checked(*a,**kw):threads.append(current_thread());return parse_pptx(*a,**kw)
        with patch('backend.livecue.ingestion.pptx.parse_pptx',side_effect=checked):result=self.outcome(self.post(command()))
        self.assertEqual(result.status,'completed');self.assertEqual(threads,[self.controller._thread])
        self.assertIsNot(threads[0],owner);view=self.until(lambda:self.controller.read().materials)
        self.assertEqual(len(view.items),2);self.assertEqual(len(view.pptx_assets),1)
    def test_worker_stop_cancels_pair_without_partial_publication(self):
        self.start();entered=Event();release=Event();old=self.flow._library
        def blocked(*a,**kw):
            entered.set()
            if not release.wait(2):raise AssertionError('Synthetic release missing')
            return parse_pptx(*a,**kw)
        with patch('backend.livecue.ingestion.pptx.parse_pptx',side_effect=blocked):
            ticket=self.post(command())
            try:self.assertTrue(entered.wait(1));self.controller.post(SessionControl.STOP,user_confirmed=True)
            finally:release.set()
            self.assertNotEqual(self.outcome(ticket).status,'completed')
        self.assertFalse(old._documents)
