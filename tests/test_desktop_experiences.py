from concurrent.futures import ThreadPoolExecutor
from threading import Event,current_thread
import time
import unittest
from unittest.mock import patch
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry,SessionControl
from backend.livecue.application.experience_interview import ExperienceInterview,InterviewDenied
from backend.livecue.application.experience_editor import ExperienceEditor,ExperienceEditCommand,ExperienceEditAction,ExperienceFactDraft
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.application.material_editor import MaterialEditor,MaterialEditCommand,MaterialEditAction
from backend.livecue.application.desktop_controller import DesktopController,WorkerPhase
from backend.livecue.domain.experiences import ExperienceLibrary,STARSection
from backend.livecue.domain.materials import TextFormat


class DesktopExperienceTests(unittest.TestCase):
    def setUp(self):
        def unavailable(*a,**kw):raise InterviewDenied('No model')
        self.session=EngineSession('synthetic-experience-desktop',SimulationRegistry())
        self.flow=ExperienceInterview(self.session,encoder=unavailable,validator=unavailable)
        self.materials=MaterialPresentation(self.session,encoder=unavailable,validator=unavailable)
        self.editor=ExperienceEditor(self.flow)
        self.controller=DesktopController(self.session,publish_interval=.05,experience_editor=self.editor,
            material_editor=MaterialEditor(self.materials));self.addCleanup(self.cleanup)
    def cleanup(self):
        self.session.stop()
        if self.controller._thread is not None:
            with ThreadPoolExecutor(max_workers=1) as pool:self.assertTrue(pool.submit(self.controller.wait_stopped,3).result(4))
        self.flow.close();self.materials.close()
    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            if value:=predicate():return value
            time.sleep(.002)
        self.fail('Synthetic experience worker timeout')
    def start(self):self.controller.start();self.until(lambda:self.controller.read().experiences)
    def command(self,*,id='exp',text='Synthetic user action'):
        return ExperienceEditCommand(ExperienceEditAction.PUT,id,None,'Synthetic experience',
            (ExperienceFactDraft('a',STARSection.ACTION,text),))
    def post(self,command=None):
        return self.controller.post_experience(command or self.command(),self.controller.read().status.expected,user_confirmed=True)
    def outcome(self,ticket):
        values=[]
        def find():
            values.extend(self.controller.drain_experience_results());return next((r for r in values if r.ticket==ticket),None)
        return self.until(find)
    def test_cached_gui_reads_and_commits_use_existing_worker(self):
        self.assertIsNone(self.controller.read().experiences);self.start();owner=current_thread()
        original=self.editor.apply;snapshot=self.editor.snapshot
        def guarded(function):
            def checked(*args,**kwargs):self.assertIsNot(current_thread(),owner);return function(*args,**kwargs)
            return checked
        with patch.object(self.editor,'apply',side_effect=guarded(original)),patch.object(self.editor,'snapshot',side_effect=guarded(snapshot)):
            result=self.outcome(self.post());self.until(lambda:self.controller.read().experiences)
        self.assertEqual(result.status,'completed');self.assertNotIn('Synthetic user action',repr(result))
        self.assertFalse(self.controller.read().experiences.items[0].source.confirmed)
    def test_registration_confirmation_selection_are_separate_worker_actions(self):
        self.start();self.outcome(self.post());source=self.until(lambda:self.controller.read().experiences).items[0].source
        select=ExperienceEditCommand(ExperienceEditAction.SELECT,selection=((source.experience_id,source.revision),))
        self.assertNotEqual(self.outcome(self.post(select)).status,'completed');self.until(lambda:self.controller.read().experiences)
        self.assertEqual(self.outcome(self.post(ExperienceEditCommand(ExperienceEditAction.CONFIRM,source.experience_id,source.revision))).status,'completed')
        self.until(lambda:self.controller.read().experiences)
        self.assertEqual(self.outcome(self.post(select)).status,'completed')
        self.assertTrue(self.until(lambda:self.controller.read().experiences).items[0].selected)
    def test_stop_cancels_staging_and_clears_both_editor_caches(self):
        self.start();entered=Event();release=Event();put=ExperienceLibrary.put
        def blocked(*args,**kwargs):entered.set();release.wait(2);return put(*args,**kwargs)
        with patch.object(ExperienceLibrary,'put',blocked):
            ticket=self.post()
            try:self.assertTrue(entered.wait(1));self.controller.post(SessionControl.STOP,user_confirmed=True)
            finally:release.set()
            self.assertNotEqual(self.outcome(ticket).status,'completed')
        self.until(lambda:self.controller.read().worker_phase is WorkerPhase.EXITED)
        view=self.controller.read();self.assertTrue(view.experience_cleanup_confirmed and view.material_cleanup_confirmed)
        self.assertIsNone(view.experiences);self.assertIsNone(view.materials);self.assertFalse(self.flow._library._entries)
    def test_material_edit_cannot_overtake_busy_experience_commit(self):
        self.start();entered=Event();release=Event();put=ExperienceLibrary.put
        def blocked(*args,**kwargs):entered.set();release.wait(2);return put(*args,**kwargs)
        with patch.object(ExperienceLibrary,'put',blocked):
            ticket=self.post()
            try:
                self.assertTrue(entered.wait(1))
                command=MaterialEditCommand(MaterialEditAction.PUT,'doc',None,TextFormat.DIRECT,'Synthetic','Synthetic')
                with self.assertRaises(ValueError):self.controller.post_material(command,self.controller.read().status.expected,user_confirmed=True)
                self.assertIsNone(self.controller.read().materials)
            finally:release.set()
            self.assertEqual(self.outcome(ticket).status,'completed')
    def test_two_pending_and_eight_uncollected_records_bounded(self):
        self.start();entered=Event();release=Event();put=ExperienceLibrary.put
        def blocked(*args,**kwargs):entered.set();release.wait(2);return put(*args,**kwargs)
        with patch.object(ExperienceLibrary,'put',blocked):
            self.post()
            try:
                self.assertTrue(entered.wait(1));self.post(self.command(id='e2'));self.post(self.command(id='e3'))
                with self.assertRaises(ValueError):self.post(self.command(id='e4'))
                self.controller.cancel_experience_edits()
            finally:release.set()
        self.until(lambda:not self.controller._experiences.busy);self.controller.drain_experience_results()
        self.until(lambda:self.controller.read().experiences)
        for i in range(8):
            self.post(self.command(text=''));self.until(lambda:len(self.controller._experiences._results)==i+1)
        with self.assertRaises(ValueError):self.post(self.command(text=''))
    def test_stale_snapshot_and_unconfirmed_gui_action_denied(self):
        self.start();old=self.controller.read().status.expected;self.outcome(self.post());self.until(lambda:self.controller.read().experiences)
        with self.assertRaises(ValueError):self.controller.post_experience(self.command(),old,user_confirmed=True)
        with self.assertRaises(ValueError):self.controller.post_experience(self.command(),self.controller.read().status.expected)


if __name__=='__main__':unittest.main()
