from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event,current_thread
import time
import unittest
from unittest.mock import patch
import test_synthetic_generation as fixtures
from backend.livecue.application.desktop_controller import DesktopController,WorkerPhase
from backend.livecue.application.engine_session import SessionControl
from backend.livecue.application.desktop_status import SessionPhase
from backend.livecue.application.material_editor import MaterialEditor
from backend.livecue.application.experience_editor import ExperienceEditor
from backend.livecue.application.manual_input_editor import ManualInputEditor,ManualInputCommand,ManualInputAction
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.interview_cards import InterviewCardProjector
from backend.livecue.application.synthetic_generation import GenerationCommand as C,GenerationMode as M
from backend.livecue.providers.contracts import Cancellation


class DesktopGenerationTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.SyntheticGenerationTests();self.fx.setUp()
        self.controller=DesktopController(self.fx.session,publish_interval=.05,material_editor=MaterialEditor(self.fx.p),
            experience_editor=ExperienceEditor(self.fx.i),manual_input_editor=ManualInputEditor(self.fx.p,self.fx.i),
            generation=self.fx.service,review_projectors=(PresentationCardProjector(self.fx.p),InterviewCardProjector(self.fx.i)))
        self.addCleanup(self.cleanup)
    def cleanup(self):
        self.fx.session.stop();self.controller._generation.cancel(close=True)
        with ThreadPoolExecutor(max_workers=1) as pool:
            if self.controller._thread is not None:self.assertTrue(pool.submit(self.controller.wait_stopped,3).result(4))
            if self.controller._generation.read().started:self.assertTrue(pool.submit(self.controller._generation.wait_stopped,3).result(4))
        self.fx.doCleanups()
    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            if value:=predicate():return value
            time.sleep(.002)
        self.fail('Synthetic generation/control timeout')
    def start(self):
        self.fx.speech();self.controller.start()
        self.until(lambda:self.controller.read().status.phase is SessionPhase.RUNNING and self.controller.read().status.controls_enabled)
    def post(self):return self.controller.post_generation(C(M.PRESENTATION,'배터리','hard'),self.controller.read().status.expected,user_confirmed=True)
    def outcome(self,ticket):
        values=[]
        def find():
            values.extend(self.controller.drain_generation_results());return next((r for r in values if r.ticket is ticket),None)
        return self.until(find)
    def card(self):return next((v.card for v in self.controller.read().review_cards if v.mode=='presentation' and v.fresh),None)
    def test_cold_no_generation_thread_then_separate_worker_executes_off_gui_and_control(self):
        self.assertFalse(self.controller.read().generation.alive);self.assertFalse(self.controller.read().generation.started)
        self.start();owner=current_thread();run=self.fx.service.run;seen=[];snapshot=self.fx.session.snapshot
        def guarded(*a,**k):
            self.assertIsNot(current_thread(),owner);self.assertIsNot(current_thread(),self.controller._thread)
            seen.append(current_thread().name);return run(*a,**k)
        def check_snapshot():self.assertIsNot(current_thread(),owner);return snapshot()
        with patch.object(self.fx.service,'run',side_effect=guarded),patch.object(self.fx.session,'snapshot',side_effect=check_snapshot):
            result=self.outcome(self.post());card=self.until(self.card)
        self.assertEqual(result.status,'completed');self.assertEqual(seen,['LiveCueSyntheticGeneration'])
        self.assertEqual(card.identity.request_id,result.request_id);self.assertNotIn('배터리',repr(result))
    def test_failed_regeneration_never_redisplays_previous_card(self):
        self.start();first=self.outcome(self.post());self.until(self.card)
        with patch.object(self.fx.provider,'_render',return_value='{bad'):
            ticket=self.post();self.assertIsNone(self.card());self.assertNotEqual(self.outcome(ticket).status,'completed')
        self.until(lambda:not self.controller.read().generation.busy)
        time.sleep(.08);self.assertIsNone(self.card());self.assertTrue(self.fx.p._drafts)
        self.assertEqual(self.fx.p._drafts[0].identity.request_id,first.request_id)
    def test_cancel_after_service_commit_before_announcement_drops_owned_outbox(self):
        self.start();entered=Event();release=Event();run=self.fx.service.run
        def block(*a,**k):value=run(*a,**k);entered.set();release.wait(2);return value
        with patch.object(self.fx.service,'run',side_effect=block):
            ticket=self.post()
            try:
                self.assertTrue(entered.wait(1));self.assertEqual(len(self.fx.p._drafts),1)
                self.assertFalse(self.controller.cancel_generation(replace(ticket),user_confirmed=True))
                self.assertTrue(self.controller.cancel_generation(ticket,user_confirmed=True))
                self.until(lambda:self.controller.read().status.phase is SessionPhase.PAUSED);self.assertIsNone(self.card())
            finally:release.set()
            self.assertEqual(self.outcome(ticket).status,'discarded')
        self.assertFalse(self.fx.p._drafts);self.assertFalse(self.fx.p._tickets)
    def test_stop_responds_on_control_worker_while_generation_is_delayed(self):
        self.start();entered=Event();release=Event();render=self.fx.provider._render
        def block(data):entered.set();release.wait(2);return render(data)
        with patch.object(self.fx.provider,'_render',side_effect=block):
            ticket=self.post()
            try:
                self.assertTrue(entered.wait(1));self.controller.post(SessionControl.STOP,user_confirmed=True)
                self.until(lambda:self.controller.read().session_closed_observed)
                self.assertTrue(self.controller.read().generation.alive);self.assertIsNone(self.card())
            finally:release.set()
            self.assertNotEqual(self.outcome(ticket).status,'completed')
        view=self.until(lambda:(v if (v:=self.controller.read()).worker_phase is WorkerPhase.EXITED else None))
        self.assertTrue(view.generation_cleanup_confirmed);self.assertFalse(view.generation.alive)
    def test_manual_edit_executes_while_generation_is_delayed_and_discards_late_card(self):
        self.start();entered=Event();release=Event();render=self.fx.provider._render
        def block(data):entered.set();release.wait(2);return render(data)
        with patch.object(self.fx.provider,'_render',side_effect=block):
            ticket=self.post()
            try:
                self.assertTrue(entered.wait(1));self.until(lambda:self.controller.read().manual_input)
                self.controller.post_manual_input(ManualInputCommand(ManualInputAction.SET_QUESTION,text='변경한 합성 질문'),
                    self.controller.read().status.expected,user_confirmed=True)
                self.until(lambda:self.controller.read().manual_input is not None and self.controller.read().manual_input.question is not None)
                self.assertIsNone(self.card())
            finally:release.set()
            self.assertNotEqual(self.outcome(ticket).status,'completed')
        self.assertFalse(self.fx.p._drafts)
    def test_only_one_outstanding_generation_no_pending_queue_behind_active_work(self):
        self.start();entered=Event();release=Event();render=self.fx.provider._render
        def block(data):entered.set();release.wait(2);return render(data)
        with patch.object(self.fx.provider,'_render',side_effect=block):
            ticket=self.post()
            try:
                self.assertTrue(entered.wait(1))
                with self.assertRaises(ValueError):self.post()
            finally:release.set()
            self.assertEqual(self.outcome(ticket).status,'completed')
    def test_eight_uncollected_results_bounded_and_stop_remains_admissible(self):
        self.start()
        for index in range(8):
            ticket=self.post();self.until(lambda:len(self.controller._generation._results)==index+1)
        with self.assertRaises(ValueError):self.post()
        self.controller.post(SessionControl.STOP,user_confirmed=True)
        self.until(lambda:self.controller.read().worker_phase is WorkerPhase.EXITED)
        self.assertEqual(len(self.controller.drain_generation_results()),8)
    def test_wrong_thread_unconfirmed_and_stale_snapshot_admission_denied(self):
        self.start();state=self.controller.read().status.expected;command=C(M.PRESENTATION,'배터리','easy')
        with self.assertRaises(ValueError):self.controller.post_generation(command,state)
        with self.assertRaises(ValueError):self.controller.post_generation(command,replace(state,epoch=state.epoch-1),user_confirmed=True)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.assertRaises(ValueError):pool.submit(self.controller.post_generation,command,state,user_confirmed=True).result(2)
        self.assertEqual(self.fx.provider.calls,0)
    def test_gui_cannot_join_generation_worker_and_closing_is_not_exit(self):
        self.start()
        with self.assertRaises(ValueError):self.controller._generation.wait_stopped(.01)
        self.assertFalse(self.controller.read().generation.cleanup_confirmed)
    def test_expired_generation_deadline_discards_late_return(self):
        self.start();entered=Event();release=Event();render=self.fx.provider._render
        def block(data):entered.set();release.wait(2);return render(data)
        def short(*a,**k):return Cancellation(time.monotonic()+.02,time.monotonic)
        with patch('backend.livecue.application.synthetic_generation_worker.Cancellation',side_effect=short),\
                patch.object(self.fx.provider,'_render',side_effect=block):
            ticket=self.post()
            try:self.assertTrue(entered.wait(1));time.sleep(.04)
            finally:release.set()
            self.assertEqual(self.outcome(ticket).status,'discarded')
        self.assertFalse(self.fx.p._drafts)
    def test_unconfirmed_shutdown_does_not_claim_generation_cleanup(self):
        self.start()
        with patch.object(self.controller._generation,'wait_stopped',return_value=False):
            self.controller.post(SessionControl.STOP,user_confirmed=True)
            view=self.until(lambda:(v if (v:=self.controller.read()).worker_phase is WorkerPhase.FAILED and not v.worker_alive else None))
        self.assertFalse(view.generation_cleanup_confirmed);self.assertEqual(view.error_code,'generation_shutdown_unconfirmed')


if __name__=='__main__':unittest.main()
