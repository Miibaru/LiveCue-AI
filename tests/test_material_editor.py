from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import time
import unittest
from unittest.mock import patch

from backend.livecue.application.engine_session import EngineSession, SimulationRegistry
from backend.livecue.application.material_presentation import MaterialPresentation, PresentationDenied
from backend.livecue.application.material_editor import (
    MaterialEditor, MaterialEditCommand, MaterialEditAction, MaterialEditDenied, validate_material_command)
from backend.livecue.domain.materials import MaterialLibrary, TextFormat
from backend.livecue.providers.contracts import Cancellation


class MaterialEditorTests(unittest.TestCase):
    def setUp(self):
        def unavailable(*args, **kwargs):
            raise PresentationDenied('No generation in editor tests')
        self.session = EngineSession('synthetic-material-editor', SimulationRegistry())
        self.flow = MaterialPresentation(self.session, encoder=unavailable, validator=unavailable)
        self.editor = MaterialEditor(self.flow)
        self.addCleanup(self.flow.close)

    def token(self):
        return Cancellation(time.monotonic()+3, time.monotonic)

    def put(self, text='synthetic material', *, document_id='synthetic-doc', revision=None,
            format=TextFormat.DIRECT, title='Synthetic title'):
        return MaterialEditCommand(MaterialEditAction.PUT, document_id, revision, format, text, title)

    def apply(self, command, **kwargs):
        return self.editor.apply(command, kwargs.pop('expected', self.session.snapshot()),
            kwargs.pop('cancellation', self.token()), user_confirmed=True, **kwargs)

    def test_cold_editor_has_no_side_effect_or_implicit_selection(self):
        initial=self.session.snapshot();view=self.editor.snapshot()
        self.assertEqual(view.expected, initial)
        self.assertEqual(view.items, ())
        view=self.apply(self.put())
        self.assertEqual(view.selection, ())
        self.assertEqual(view.expected.context_revision, initial.context_revision+1)
        self.assertTrue(view.expected.paused)

    def test_direct_utf8_bom_txt_md_and_locations(self):
        for i,(format,value) in enumerate(((TextFormat.DIRECT,'한글\r\n둘째 줄'),
                (TextFormat.TXT,b'\xef\xbb\xbfsynthetic\r\nsecond'),
                (TextFormat.MD,b'# Synthetic\n[no fetch](https://synthetic.invalid)'))):
            view=self.apply(self.put(value,document_id='doc-'+str(i),format=format))
            source=view.items[-1].source
            self.assertEqual(source.format,format)
            citation=self.flow._library.cite(source.document_id,source.revision,0,2)
            self.assertEqual(citation.line_start,1)
            self.assertEqual(citation.quote,source.text[:2])

    def test_select_is_explicit_current_revision_and_idempotent(self):
        view=self.apply(self.put());source=view.items[0].source
        command=MaterialEditCommand(MaterialEditAction.SELECT,selection=((source.document_id,source.revision),))
        selected=self.apply(command)
        self.assertTrue(selected.items[0].selected)
        self.assertEqual(self.apply(command),selected)

    def test_edit_and_delete_remove_old_selection_and_increment_once(self):
        view=self.apply(self.put());old=view.items[0].source
        self.apply(MaterialEditCommand(MaterialEditAction.SELECT,selection=((old.document_id,old.revision),)))
        before=self.session.snapshot()
        view=self.apply(self.put('new synthetic text',revision=old.revision))
        self.assertEqual(view.selection,())
        self.assertEqual(view.expected.context_revision,before.context_revision+1)
        source=view.items[0].source
        view=self.apply(MaterialEditCommand(MaterialEditAction.DELETE,source.document_id,source.revision))
        self.assertFalse(view.items)

    def test_stale_source_revision_preserves_library_and_session(self):
        view=self.apply(self.put());baseline=self.session.snapshot();library=self.flow._library
        with self.assertRaises(MaterialEditDenied):self.apply(self.put('new',revision=999))
        self.assertIs(self.flow._library,library)
        self.assertEqual(self.editor.snapshot(),view)
        self.assertEqual(self.session.snapshot(),baseline)

    def test_invalid_parse_preserves_current_selection_and_titles(self):
        view=self.apply(self.put());source=view.items[0].source
        self.apply(MaterialEditCommand(MaterialEditAction.SELECT,selection=((source.document_id,source.revision),)))
        before=self.editor.snapshot()
        for value in (b'\xff',b'',b'\x00binary'):
            with self.assertRaises(MaterialEditDenied):
                self.apply(self.put(value,revision=source.revision,format=TextFormat.TXT,title='changed'))
            self.assertEqual(self.editor.snapshot(),before)

    def test_old_session_snapshot_cannot_commit_after_pause_or_configuration(self):
        expected=self.session.snapshot();self.session.resume()
        with self.assertRaises(MaterialEditDenied):self.apply(self.put(),expected=expected)
        self.assertEqual(self.editor.snapshot().items,())

    def test_cancellation_before_work_has_no_mutation(self):
        token=self.token();token.cancel()
        with self.assertRaises(MaterialEditDenied):self.apply(self.put(),cancellation=token)
        self.assertEqual(self.editor.snapshot().items,())

    def test_cancel_after_parse_before_commit_discards_staged_data(self):
        token=self.token();parse=MaterialLibrary._parse
        def cancel_after_parse(library,*args):
            result=parse(library,*args);token.cancel();return result
        with patch.object(MaterialLibrary,'_parse',cancel_after_parse):
            with self.assertRaises(MaterialEditDenied):self.apply(self.put(),cancellation=token)
        self.assertFalse(self.editor.snapshot().items)
        self.assertEqual(self.editor.snapshot().version,0)

    def race_during_parse(self, mutation):
        entered=Event();release=Event();parse=MaterialLibrary._parse
        expected=self.session.snapshot()
        def blocked(library,*args):
            entered.set()
            if not release.wait(2):raise AssertionError('Test release missing')
            return parse(library,*args)
        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(MaterialLibrary,'_parse',blocked):
            future=pool.submit(self.apply,self.put(),expected=expected)
            try:
                self.assertTrue(entered.wait(1));mutation()
            finally:release.set()
            with self.assertRaises(MaterialEditDenied):future.result(2)

    def test_stop_during_parse_commits_no_new_source(self):
        library=self.flow._library
        self.race_during_parse(self.session.stop)
        self.assertFalse(library._documents)
        self.assertTrue(self.session.snapshot().closed)

    def test_external_control_during_parse_rejects_without_holding_session_lock(self):
        self.race_during_parse(self.session.resume)
        self.assertFalse(self.editor.snapshot().items)
        self.assertFalse(self.session.snapshot().paused)

    def test_external_material_edit_during_staging_preserves_external_change(self):
        # Parsing direct input in a separate workflow call must not be blocked by
        # this editor's staging lock; use select mutation for a bounded race.
        entered=Event();release=Event();parse=MaterialLibrary._parse
        self.apply(self.put());source=self.editor.snapshot().items[0].source
        expected=self.session.snapshot()
        def blocked(library,*args):
            entered.set();release.wait(2);return parse(library,*args)
        with ThreadPoolExecutor(max_workers=1) as pool,patch.object(MaterialLibrary,'_parse',blocked):
            future=pool.submit(self.apply,self.put('replacement',revision=source.revision),expected=expected)
            try:
                self.assertTrue(entered.wait(1))
                self.flow.select_materials(((source.document_id,source.revision),),user_confirmed=True)
            finally:release.set()
            with self.assertRaises(MaterialEditDenied):future.result(2)
        self.assertEqual(self.editor.snapshot().items[0].source.text,'synthetic material')
        self.assertTrue(self.editor.snapshot().items[0].selected)

    def test_titles_and_body_are_hidden_in_diagnostic_repr(self):
        command=self.put('private synthetic body',title='private synthetic title')
        view=self.apply(command)
        for value in (command,view,view.items[0]):
            self.assertNotIn('private synthetic body',repr(value))
            self.assertNotIn('private synthetic title',repr(value))

    def test_admission_is_bounded_and_performs_no_parse(self):
        with patch.object(MaterialLibrary,'_parse',side_effect=AssertionError):
            validate_material_command(self.put())
        for command in (self.put('x'*1_000_001),self.put(title=''),self.put(title='bad\ntitle'),
                self.put(title='bad\ud800title'),self.put(title='bad\x01title'),
                replace(self.put(),expected_revision=True),replace(self.put(),selection=[]),
                MaterialEditCommand(MaterialEditAction.SELECT,selection=(('doc',1),('doc',1))),
                MaterialEditCommand(MaterialEditAction.DELETE,'doc',None),
                MaterialEditCommand(MaterialEditAction.SELECT,value='unexpected')):
            with self.assertRaises(MaterialEditDenied):validate_material_command(command)

    def test_confirmation_and_real_workflow_required(self):
        with self.assertRaises(MaterialEditDenied):MaterialEditor(object())
        with self.assertRaises(MaterialEditDenied):
            self.editor.apply(self.put(),self.session.snapshot(),self.token())

    def test_actual_review_draft_and_old_generation_ticket_invalidated(self):
        import test_material_presentation as fixtures
        fx=fixtures.MaterialPresentationTests();fx.setUp()
        try:
            source=fx.seed();ticket=fx.ticket()
            self.assertEqual(fx.flow.run(ticket,fx.token()).status,'completed')
            self.assertTrue(fx.flow.drafts())
            old=fx.ticket('waiting-generation')
            calls=fx.provider.calls
            editor=MaterialEditor(fx.flow)
            state=fx.session.snapshot()
            result=editor.apply(self.put('합성 교체 자료',document_id=source.document_id,
                revision=source.revision),state,fx.token(),user_confirmed=True)
            self.assertEqual(fx.flow.drafts(),())
            self.assertFalse(result.selection)
            self.assertTrue(result.expected.paused)
            with self.assertRaises(PresentationDenied):fx.flow.run(old,fx.token())
            self.assertEqual(fx.provider.calls,calls)
        finally:fx.tearDown();fx.doCleanups()

    def test_two_editors_cannot_overwrite_changed_context(self):
        other=MaterialEditor(self.flow);expected=self.session.snapshot()
        self.apply(self.put())
        with self.assertRaises(MaterialEditDenied):
            other.apply(self.put('other text'),expected,self.token(),user_confirmed=True)
        self.assertEqual(self.editor.snapshot().items[0].source.text,'synthetic material')


if __name__=='__main__':unittest.main()
