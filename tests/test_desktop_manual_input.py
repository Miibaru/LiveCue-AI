from concurrent.futures import ThreadPoolExecutor
from threading import Event,current_thread
import time
import unittest
from unittest.mock import patch
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry,SessionControl
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.application.experience_interview import ExperienceInterview
from backend.livecue.application.material_editor import MaterialEditor,MaterialEditAction,MaterialEditCommand
from backend.livecue.application.experience_editor import ExperienceEditor,ExperienceEditAction,ExperienceEditCommand
from backend.livecue.application.manual_input_editor import ManualInputEditor,ManualInputAction as A,ManualInputCommand as C
from backend.livecue.application.desktop_controller import DesktopController,WorkerPhase
from backend.livecue.domain.materials import TextFormat


class DesktopManualInputTests(unittest.TestCase):
    def setUp(self):
        def denied(*a,**k):raise AssertionError('No model calls')
        self.session=EngineSession('synthetic-manual-worker',SimulationRegistry())
        self.p=MaterialPresentation(self.session,encoder=denied,validator=denied)
        self.i=ExperienceInterview(self.session,encoder=denied,validator=denied)
        self.editor=ManualInputEditor(self.p,self.i)
        self.controller=DesktopController(self.session,publish_interval=.05,material_editor=MaterialEditor(self.p),
            experience_editor=ExperienceEditor(self.i),manual_input_editor=self.editor)
        self.addCleanup(self.cleanup)
    def cleanup(self):
        self.session.stop()
        if self.controller._thread is not None:
            with ThreadPoolExecutor(max_workers=1) as pool:self.assertTrue(pool.submit(self.controller.wait_stopped,3).result(4))
        self.p.close();self.i.close()
    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            if value:=predicate():return value
            time.sleep(.002)
        self.fail('Synthetic manual input worker timeout')
    def start(self):self.controller.start();self.until(lambda:self.controller.read().manual_input)
    def post(self,command=None):
        return self.controller.post_manual_input(command or C(A.SET_QUESTION,text='Synthetic manual question'),
            self.controller.read().status.expected,user_confirmed=True)
    def outcome(self,ticket):
        values=[]
        def find():
            values.extend(self.controller.drain_manual_input_results());return next((r for r in values if r.ticket==ticket),None)
        return self.until(find)
    def test_actual_edits_and_catalog_reads_only_on_existing_worker(self):
        self.assertIsNone(self.controller.read().manual_input);self.start();owner=current_thread()
        def guard(function):
            def checked(*a,**k):self.assertIsNot(current_thread(),owner);return function(*a,**k)
            return checked
        with patch.object(self.editor,'apply',side_effect=guard(self.editor.apply)),patch.object(self.editor,'snapshot',side_effect=guard(self.editor.snapshot)):
            result=self.outcome(self.post());catalog=self.until(lambda:self.controller.read().manual_input)
        self.assertEqual(result.status,'completed');self.assertFalse(catalog.question.confirmed)
        self.assertNotIn('Synthetic manual question',repr(result));self.assertEqual(self.controller._thread.name,'LiveCueDesktopControl')
    def test_confirmation_and_revoke_are_separate_worker_actions(self):
        self.start();self.outcome(self.post());self.until(lambda:self.controller.read().manual_input)
        self.assertEqual(self.outcome(self.post(C(A.CONFIRM_QUESTION,expected_revision=1))).status,'completed')
        self.assertTrue(self.until(lambda:self.controller.read().manual_input).question.confirmed)
        self.assertEqual(self.outcome(self.post(C(A.REVOKE_QUESTION,expected_revision=1))).status,'completed')
        self.assertFalse(self.until(lambda:self.controller.read().manual_input).question.confirmed)
    def test_stop_cancels_inflight_before_mutation_and_releases_all_editor_caches(self):
        self.start();entered=Event();release=Event();apply=self.editor.apply
        def blocked(*a,**k):entered.set();release.wait(2);return apply(*a,**k)
        with patch.object(self.editor,'apply',blocked):
            ticket=self.post()
            try:self.assertTrue(entered.wait(1));self.controller.post(SessionControl.STOP,user_confirmed=True)
            finally:release.set()
            self.assertNotEqual(self.outcome(ticket).status,'completed')
        view=self.until(lambda:(v if (v:=self.controller.read()).worker_phase is WorkerPhase.EXITED else None))
        self.assertIsNone(self.i._question);self.assertIsNone(view.manual_input)
        self.assertTrue(view.manual_input_cleanup_confirmed and view.experience_cleanup_confirmed and view.material_cleanup_confirmed)
    def test_other_editors_cannot_overtake_busy_manual_input(self):
        self.start();entered=Event();release=Event();apply=self.editor.apply
        def blocked(*a,**k):entered.set();release.wait(2);return apply(*a,**k)
        with patch.object(self.editor,'apply',blocked):
            ticket=self.post()
            try:
                self.assertTrue(entered.wait(1));view=self.controller.read()
                self.assertIsNone(view.materials);self.assertIsNone(view.experiences);self.assertIsNone(view.manual_input)
                with self.assertRaises(ValueError):self.controller.post_experience(ExperienceEditCommand(ExperienceEditAction.SELECT),view.status.expected,user_confirmed=True)
                with self.assertRaises(ValueError):self.controller.post_material(MaterialEditCommand(MaterialEditAction.PUT,'d',None,TextFormat.DIRECT,'Synthetic','Synthetic'),view.status.expected,user_confirmed=True)
            finally:release.set()
            self.assertEqual(self.outcome(ticket).status,'completed')
    def test_two_pending_and_eight_results_bound_private_queue(self):
        self.start();entered=Event();release=Event();apply=self.editor.apply
        def blocked(*a,**k):entered.set();release.wait(2);return apply(*a,**k)
        with patch.object(self.editor,'apply',blocked):
            self.post()
            try:
                self.assertTrue(entered.wait(1));self.post();self.post()
                with self.assertRaises(ValueError):self.post()
                self.controller.cancel_manual_input()
            finally:release.set()
        self.until(lambda:not self.controller._manual_input.busy);self.controller.drain_manual_input_results()
        self.until(lambda:self.controller.read().manual_input)
        # Valid shapes but no such question revision: no context mutation.
        for index in range(8):
            self.post(C(A.CONFIRM_QUESTION,expected_revision=99))
            self.until(lambda:len(self.controller._manual_input._results)==index+1)
        with self.assertRaises(ValueError):self.post(C(A.CONFIRM_QUESTION,expected_revision=99))
    def test_stale_snapshot_and_non_gui_or_unconfirmed_posts_denied(self):
        self.start();old=self.controller.read().status.expected;self.outcome(self.post())
        self.until(lambda:self.controller.read().manual_input)
        command=C(A.SET_QUESTION,expected_revision=1,text='Synthetic edit')
        with self.assertRaises(ValueError):self.controller.post_manual_input(command,old,user_confirmed=True)
        state=self.controller.read().status.expected
        with self.assertRaises(ValueError):self.controller.post_manual_input(command,state)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.assertRaises(ValueError):pool.submit(self.controller.post_manual_input,command,state,user_confirmed=True).result(2)
    def test_editing_different_workflows_from_displayed_libraries_is_denied(self):
        other=MaterialPresentation(self.session,encoder=lambda *a:None,validator=lambda *a:None)
        self.addCleanup(other.close)
        with self.assertRaises(ValueError):DesktopController(self.session,material_editor=MaterialEditor(other),manual_input_editor=self.editor)


if __name__=='__main__':unittest.main()
