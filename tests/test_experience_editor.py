from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import time
import unittest
from unittest.mock import patch

from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.experience_interview import ExperienceInterview,InterviewDenied
from backend.livecue.application.experience_editor import (ExperienceEditor,ExperienceEditCommand,
    ExperienceEditAction,ExperienceFactDraft,ExperienceEditDenied,validate_experience_command)
from backend.livecue.domain.experiences import STARSection,ExperienceLibrary
from backend.livecue.providers.contracts import Cancellation


class ExperienceEditorTests(unittest.TestCase):
    def setUp(self):
        def unavailable(*a,**kw):raise InterviewDenied('No provider')
        self.session=EngineSession('synthetic-experience-editor',SimulationRegistry())
        self.flow=ExperienceInterview(self.session,encoder=unavailable,validator=unavailable)
        self.editor=ExperienceEditor(self.flow);self.addCleanup(self.flow.close)

    def token(self):return Cancellation(time.monotonic()+3,time.monotonic)
    def command(self,*,experience_id='synthetic-exp',revision=None,notes='Unregistered synthetic memo'):
        return ExperienceEditCommand(ExperienceEditAction.PUT,experience_id,revision,'Synthetic experience',(
            ExperienceFactDraft('s',STARSection.SITUATION,'합성 상황😀',('testing',)),
            ExperienceFactDraft('a',STARSection.ACTION,'합성 점검 3개를 수행했다.',('testing',)),
            ExperienceFactDraft('r',STARSection.RESULT,'합성 문제를 발견했다.'),),notes)
    def apply(self,command,*,expected=None,token=None):
        return self.editor.apply(command,expected or self.session.snapshot(),token or self.token(),user_confirmed=True)
    def confirm(self,source):
        return self.apply(ExperienceEditCommand(ExperienceEditAction.CONFIRM,source.experience_id,source.revision))

    def test_exact_user_rows_registered_with_unicode_offsets_and_notes_excluded(self):
        initial=self.session.snapshot();view=self.apply(self.command());entry=view.items[0];source=entry.source
        self.assertEqual(view.expected.context_revision,initial.context_revision+1)
        for draft,fact in zip(self.command().facts,source.facts):
            self.assertEqual(source.text[fact.start:fact.end],draft.text)
        self.assertEqual(entry.notes,'Unregistered synthetic memo')
        self.assertFalse(source.confirmed);self.assertFalse(entry.selected)
        self.assertTrue(view.expected.paused)

    def test_explicit_fact_confirmation_before_selection(self):
        source=self.apply(self.command()).items[0].source
        select=ExperienceEditCommand(ExperienceEditAction.SELECT,selection=((source.experience_id,source.revision),))
        with self.assertRaises(ExperienceEditDenied):self.apply(select)
        confirmed=self.confirm(source).items[0].source
        self.assertTrue(confirmed.confirmed)
        selected=self.apply(select);self.assertTrue(selected.items[0].selected)
        self.assertTrue(self.flow._library.validate_selection(self.flow._selection))

    def test_edit_clears_confirmation_and_selection_preserves_lineage(self):
        source=self.apply(self.command()).items[0].source;lineage=self.flow.experience_lineage(source)
        self.confirm(source)
        self.apply(ExperienceEditCommand(ExperienceEditAction.SELECT,selection=((source.experience_id,source.revision),)))
        current=self.apply(self.command(revision=source.revision)).items[0].source
        self.assertFalse(current.confirmed);self.assertFalse(self.editor.snapshot().selection)
        self.assertGreater(current.revision,source.revision)
        self.assertIs(self.flow.experience_lineage(current),lineage)

    def test_delete_recreate_does_not_restore_old_lineage(self):
        source=self.apply(self.command()).items[0].source;lineage=self.flow.experience_lineage(source)
        self.apply(ExperienceEditCommand(ExperienceEditAction.DELETE,source.experience_id,source.revision))
        source=self.apply(self.command()).items[0].source
        self.assertIsNot(self.flow.experience_lineage(source),lineage)
        self.assertFalse(self.flow.lineage_is_current(lineage))

    def test_notes_do_not_accumulate_new_separators_on_repeated_edit(self):
        command=self.command(notes='\nSynthetic notes\n')
        view=self.apply(command)
        original=view.items[0].source.text
        for _ in range(3):
            entry=view.items[0]
            view=self.apply(ExperienceEditCommand(ExperienceEditAction.PUT,entry.source.experience_id,
                entry.source.revision,entry.title,entry.facts,entry.notes))
            self.assertEqual(view.items[0].source.text,original)

    def test_existing_fact_ids_tags_and_unregistered_text_are_visible_without_inference(self):
        import test_experience_interview as fixtures
        fx=fixtures.ExperienceInterviewTests();fx.setUp()
        try:
            fx.seed();editor=ExperienceEditor(fx.flow);entry=editor.snapshot().items[0]
            self.assertEqual(entry.facts[0].fact_id,'action');self.assertEqual(entry.facts[0].tags,('testing',))
            self.assertIn('미등록 메모 표식',entry.notes)
            self.assertNotIn('미등록 메모 표식',entry.facts[0].text)
            self.assertEqual(fx.provider.calls,0)
        finally:fx.tearDown();fx.doCleanups()

    def test_actual_review_and_waiting_generation_invalidated_without_extra_provider_call(self):
        import test_experience_interview as fixtures
        fx=fixtures.ExperienceInterviewTests();fx.setUp()
        try:
            _,source=fx.seed();self.assertEqual(fx.flow.run(fx.ticket(),fx.token()).status,'completed')
            old=fx.ticket('waiting');calls=fx.provider.calls;editor=ExperienceEditor(fx.flow)
            editor.apply(self.command(experience_id=source.experience_id,revision=source.revision),
                fx.session.snapshot(),fx.token(),user_confirmed=True)
            self.assertFalse(fx.flow.drafts())
            with self.assertRaises(InterviewDenied):fx.flow.run(old,fx.token())
            self.assertEqual(fx.provider.calls,calls)
        finally:fx.tearDown();fx.doCleanups()

    def test_confirmation_without_action_fact_rejected(self):
        command=replace(self.command(),facts=(ExperienceFactDraft('s',STARSection.SITUATION,'Synthetic situation'),))
        source=self.apply(command).items[0].source
        with self.assertRaises(ExperienceEditDenied):self.confirm(source)
        self.assertFalse(self.editor.snapshot().items[0].source.confirmed)

    def test_blank_rows_ignored_but_blank_tagged_row_is_not_silently_dropped(self):
        command=replace(self.command(),facts=(ExperienceFactDraft('a',STARSection.ACTION,''),))
        source=self.apply(command).items[0].source
        self.assertFalse(source.facts)
        with self.assertRaises(ExperienceEditDenied):
            self.apply(replace(command,expected_revision=source.revision,
                facts=(ExperienceFactDraft('a',STARSection.ACTION,'',('testing',)),)))

    def test_invalid_facts_total_text_and_tags_preserve_previous_registration(self):
        view=self.apply(self.command());source=view.items[0].source
        for command in [replace(self.command(revision=source.revision),facts=(ExperienceFactDraft('x',STARSection.ACTION,'x',('UPPER',)),)),
                replace(self.command(revision=source.revision),notes='x'*2000),
                replace(self.command(revision=source.revision),facts=(ExperienceFactDraft('x',STARSection.ACTION,'\ud800'),))]:
            with self.assertRaises(ExperienceEditDenied):self.apply(command)
            self.assertEqual(self.editor.snapshot(),view)

    def test_stale_revision_session_and_cancel_preserve_original(self):
        view=self.apply(self.command())
        with self.assertRaises(ExperienceEditDenied):self.apply(self.command(revision=999))
        token=self.token();token.cancel()
        with self.assertRaises(ExperienceEditDenied):self.apply(self.command(),token=token)
        expected=self.session.snapshot();self.session.resume()
        with self.assertRaises(ExperienceEditDenied):self.apply(self.command(),expected=expected)
        self.assertIs(self.editor.snapshot().items[0].source,view.items[0].source)

    def test_stop_during_staging_prevents_final_swap(self):
        entered=Event();release=Event();put=ExperienceLibrary.put
        def blocked(*args,**kwargs):entered.set();release.wait(2);return put(*args,**kwargs)
        original=self.flow._library
        with ThreadPoolExecutor(max_workers=1) as pool,patch.object(ExperienceLibrary,'put',blocked):
            future=pool.submit(self.apply,self.command())
            try:self.assertTrue(entered.wait(1));self.session.stop()
            finally:release.set()
            with self.assertRaises(ExperienceEditDenied):future.result(2)
        self.assertIs(self.flow._library,original);self.assertFalse(original._entries)

    def test_revoke_deselects_and_same_source_revision_cannot_restore_confirmation(self):
        source=self.apply(self.command()).items[0].source;self.confirm(source)
        self.apply(ExperienceEditCommand(ExperienceEditAction.SELECT,selection=((source.experience_id,source.revision),)))
        old=self.session.snapshot()
        view=self.apply(ExperienceEditCommand(ExperienceEditAction.REVOKE,source.experience_id,source.revision))
        self.assertFalse(view.selection);self.assertFalse(view.items[0].source.confirmed)
        with self.assertRaises(ExperienceEditDenied):
            self.apply(ExperienceEditCommand(ExperienceEditAction.CONFIRM,source.experience_id,source.revision),expected=old)

    def test_command_bounds_and_confirmation_are_explicit(self):
        with patch.object(ExperienceLibrary,'_facts',side_effect=AssertionError):validate_experience_command(self.command())
        for command in (replace(self.command(),facts=self.command().facts*6),replace(self.command(),title='bad\ud800'),
                replace(self.command(),expected_revision=True),ExperienceEditCommand(ExperienceEditAction.SELECT,selection=(('a',1),)*5)):
            with self.assertRaises(ExperienceEditDenied):validate_experience_command(command)
        with self.assertRaises(ExperienceEditDenied):self.editor.apply(self.command(),self.session.snapshot(),self.token())

    def test_diagnostic_repr_hides_registered_quotes_notes_and_title(self):
        command=self.command();view=self.apply(command)
        for value in (command,view,view.items[0],view.items[0].facts[0]):
            for text in ('Synthetic experience','Unregistered synthetic memo',*(f.text for f in command.facts)):
                self.assertNotIn(text,repr(value))

    def test_cancel_after_staged_confirmation_does_not_confirm_original(self):
        source=self.apply(self.command()).items[0].source;token=self.token();confirm=ExperienceLibrary.confirm
        def cancelled(*args,**kwargs):
            result=confirm(*args,**kwargs);token.cancel();return result
        with patch.object(ExperienceLibrary,'confirm',cancelled):
            with self.assertRaises(ExperienceEditDenied):
                self.apply(ExperienceEditCommand(ExperienceEditAction.CONFIRM,source.experience_id,source.revision),token=token)
        self.assertFalse(self.editor.snapshot().items[0].source.confirmed)

    def test_selected_text_budget_remains_enforced_after_staging(self):
        selected=[]
        for i in range(4):
            command=replace(self.command(experience_id='exp-'+str(i),notes='n'*1200),
                facts=(ExperienceFactDraft('a',STARSection.ACTION,'a'*400),))
            source=self.apply(command).items[-1].source;self.confirm(source)
            selected.append((source.experience_id,source.revision))
        before=self.editor.snapshot()
        with self.assertRaises(ExperienceEditDenied):
            self.apply(ExperienceEditCommand(ExperienceEditAction.SELECT,selection=tuple(selected)))
        self.assertEqual(self.editor.snapshot(),before)

    def test_edited_confirmed_facts_reach_existing_pipeline_but_notes_do_not(self):
        import json
        import test_experience_interview as fixtures
        fx=fixtures.ExperienceInterviewTests();fx.setUp()
        try:
            _,source=fx.seed();editor=ExperienceEditor(fx.flow)
            current=editor.apply(self.command(experience_id=source.experience_id,revision=source.revision),
                fx.session.snapshot(),fx.token(),user_confirmed=True).items[0].source
            for command in (ExperienceEditCommand(ExperienceEditAction.CONFIRM,current.experience_id,current.revision),
                    ExperienceEditCommand(ExperienceEditAction.SELECT,selection=((current.experience_id,current.revision),))):
                editor.apply(command,fx.session.snapshot(),fx.token(),user_confirmed=True)
            fx.session.resume()
            self.assertEqual(fx.flow.run(fx.ticket(),fx.token()).status,'completed')
            payload=json.dumps(fx.provider.payloads[-1],ensure_ascii=False)
            self.assertNotIn('Unregistered synthetic memo',payload)
            self.assertTrue(fx.flow.drafts()[0].facts)
        finally:fx.tearDown();fx.doCleanups()


if __name__=='__main__':unittest.main()
