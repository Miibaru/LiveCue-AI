"""Actual fixed synthetic child under desktop worker lifecycle; no models or network."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event,current_thread
import time
import unittest
from unittest.mock import patch
import test_synthetic_generation as fixtures
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry,SessionControl
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.application.experience_interview import ExperienceInterview
from backend.livecue.application.presentation_contract import encode as pe,validate as pv
from backend.livecue.application.interview_contract import encode as ie,validate as iv
from backend.livecue.application.synthetic_generation import SyntheticGeneration,GenerationCommand as C,GenerationMode as M
from backend.livecue.application.desktop_controller import DesktopController,WorkerPhase
from backend.livecue.application.desktop_status import SessionPhase
from backend.livecue.application.material_editor import MaterialEditor
from backend.livecue.application.experience_editor import ExperienceEditor
from backend.livecue.application.manual_input_editor import ManualInputEditor
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.interview_cards import InterviewCardProjector
from backend.livecue.providers.process_grounded import ProcessGroundedProvider


class ProcessGenerationLifecycleTests(unittest.TestCase):
    token=fixtures.SyntheticGenerationTests.token
    speech=fixtures.SyntheticGenerationTests.speech
    seed_interview=fixtures.SyntheticGenerationTests.seed_interview
    def setUp(self):
        self.provider=ProcessGroundedProvider(synthetic_mode=True,delay_ms=80)
        self.session=EngineSession('synthetic-lifecycle',SimulationRegistry(llm=(self.provider,)))
        self.p=MaterialPresentation(self.session,encoder=pe,validator=pv)
        self.i=ExperienceInterview(self.session,encoder=ie,validator=iv)
        self.service=SyntheticGeneration(self.p,self.i,self.provider,synthetic_mode=True)
        self.controller=DesktopController(self.session,publish_interval=.05,material_editor=MaterialEditor(self.p),
            experience_editor=ExperienceEditor(self.i),manual_input_editor=ManualInputEditor(self.p,self.i),
            generation=self.service,review_projectors=(PresentationCardProjector(self.p),InterviewCardProjector(self.i)))
        self.addCleanup(self.cleanup)
    def cleanup(self):
        self.session.stop();self.controller._generation.cancel(close=True)
        with ThreadPoolExecutor(1) as pool:
            if self.controller._thread is not None:self.assertTrue(pool.submit(self.controller.wait_stopped,4).result(5))
            self.assertTrue(pool.submit(self.controller._generation.wait_stopped,3).result(4))
        v=self.provider.read()
        if v is not None:
            self.assertTrue(v.cleanup_confirmed);self.assertTrue(v.child_exit_confirmed)
            self.assertFalse(v.supervisor_alive);self.assertFalse(v.io_threads_alive);self.assertFalse(v.child_alive_observed)
        self.p.close();self.i.close()
    def until(self,predicate,timeout=4):
        end=time.monotonic()+timeout
        while time.monotonic()<end:
            if value:=predicate():return value
            time.sleep(.003)
        self.fail('synthetic process lifecycle timeout')
    def start(self):
        self.speech();self.controller.start()
        return self.until(lambda:(v if (v:=self.controller.read()).generation.ready and v.status.controls_enabled else None))
    def post(self,command=None):
        return self.controller.post_generation(command or C(M.PRESENTATION,'배터리','hard'),self.controller.read().status.expected,user_confirmed=True)
    def outcome(self,ticket):
        values=[]
        def find():
            values.extend(self.controller.drain_generation_results());return next((v for v in values if v.ticket is ticket),None)
        return self.until(find)
    def card(self,mode='presentation'):
        return next((v.card for v in self.controller.read().review_cards if v.mode==mode and v.fresh),None)
    def stop(self):
        self.controller.post(SessionControl.STOP,user_confirmed=True)
        return self.until(lambda:(v if not (v:=self.controller.read()).worker_alive else None))
    def test_cold_warmup_blocks_admission_and_stop_before_native_start_cleans(self):
        self.assertIsNone(self.provider.read());self.speech();entered=Event();release=Event();start=self.provider.start
        def hold(*a,**k):entered.set();release.wait(2);return start(*a,**k)
        with patch.object(self.provider,'start',side_effect=hold):
            self.controller.start()
            try:
                self.assertTrue(entered.wait(1));self.until(lambda:self.controller.read().status.controls_enabled)
                self.assertFalse(self.controller.read().generation.ready)
                with self.assertRaises(ValueError):self.post()
                self.controller.post(SessionControl.STOP,user_confirmed=True)
                self.until(lambda:self.session.snapshot().closed)
            finally:release.set()
            self.until(lambda:not self.controller.read().worker_alive)
        self.assertIsNone(self.provider.read());self.assertTrue(self.controller.read().generation_cleanup_confirmed)
    def test_start_generate_close_one_owner_join_distinct_and_gui_cache_only(self):
        seen={};owner=current_thread()
        def wrap(name,fn):
            def call(*a,**k):
                self.assertIsNot(current_thread(),owner);seen.setdefault(name,[]).append(current_thread().name)
                return fn(*a,**k)
            return call
        with patch.object(self.provider,'start',side_effect=wrap('start',self.provider.start)),\
             patch.object(self.provider,'generate',side_effect=wrap('generate',self.provider.generate)),\
             patch.object(self.provider,'close',side_effect=wrap('close',self.provider.close)),\
             patch.object(self.provider,'wait_stopped',side_effect=wrap('join',self.provider.wait_stopped)),\
             patch.object(self.provider,'read',side_effect=wrap('read',self.provider.read)):
            self.start();self.assertEqual(self.outcome(self.post()).status,'completed');self.until(self.card)
            v=self.stop();self.assertTrue(v.generation_cleanup_confirmed)
        for key in ('start','generate','close'):self.assertEqual(set(seen[key]),{'LiveCueSyntheticGeneration'})
        self.assertEqual(set(seen['join']),{'LiveCueDesktopControl'})
        self.assertNotIn(owner.name,seen['read'])
    def test_three_difficulties_original_manual_evidence_after_actual_child_roundtrip(self):
        self.start()
        for difficulty in ('easy','medium','hard'):
            result=self.outcome(self.post(C(M.PRESENTATION,'배터리',difficulty)))
            self.assertEqual(result.status,'completed')
            card=self.until(lambda:(v if (v:=self.card()) and v.identity.request_id==result.request_id else None))
            self.assertEqual(card.difficulty,difficulty);self.assertEqual(card.transcript_evidence[0].origin,'manual_confirmed')
        self.assertEqual(self.provider.calls,3)
    def test_registered_experience_card_restored_from_original_parent_request(self):
        e=self.seed_interview();self.start();result=self.outcome(self.post(C(M.INTERVIEW)))
        self.assertEqual(result.status,'completed');card=self.until(lambda:self.card('interview'))
        self.assertEqual(card.experiences[0].facts[0].text,e.quote('action'))
        self.assertNotIn('미등록 메모',repr(card));self.assertIsNone(self.provider._request)
    def test_cancel_pauses_control_discards_card_and_keeps_child_owned_until_stop(self):
        self.provider._delay=600;self.start();ticket=self.post();self.until(lambda:self.provider.calls==1)
        self.assertTrue(self.controller.cancel_generation(ticket,user_confirmed=True))
        self.until(lambda:self.controller.read().status.phase is SessionPhase.PAUSED)
        self.assertNotEqual(self.outcome(ticket).status,'completed');self.assertIsNone(self.card())
        self.assertFalse(self.provider.read().cleanup_confirmed);self.assertTrue(self.stop().generation_cleanup_confirmed)
    def test_stop_during_actual_generation_joins_child_and_clears_request(self):
        self.provider._delay=600;self.start();ticket=self.post();self.until(lambda:self.provider.calls==1)
        v=self.stop();self.assertTrue(v.generation_cleanup_confirmed);self.assertFalse(v.generation.alive)
        self.assertNotEqual(self.outcome(ticket).status,'completed');self.assertIsNone(self.provider._outer)
    def test_idle_unexpected_child_exit_disables_generation_without_auto_restart(self):
        self.start();worker=self.provider._worker;process=worker._process
        # Only the exact test-owned Popen handle, never a PID lookup/kill.
        process.terminate()
        self.until(lambda:self.controller.read().generation.error_code is not None)
        with self.assertRaises(ValueError):self.post()
        self.assertEqual(self.provider.calls,0);self.assertIs(self.provider._worker,worker);self.assertIsNotNone(process.returncode)
        self.assertTrue(self.stop().generation_cleanup_confirmed)
    def test_start_failure_before_child_has_confirmed_empty_cleanup_and_no_fallback(self):
        with patch.object(self.provider,'start',side_effect=RuntimeError('synthetic-private-sentinel')):
            self.speech();self.controller.start();self.until(lambda:self.controller.read().generation.exited)
            self.assertEqual(self.controller.read().generation.error_code,'generation_process_start_failed')
            v=self.stop();self.assertTrue(v.generation_cleanup_confirmed)
        self.assertIsNone(self.provider.read());self.assertEqual(self.provider.calls,0)
    def test_unconfirmed_native_join_never_claims_cleanup(self):
        self.start()
        with patch.object(self.provider,'wait_stopped',return_value=False):
            v=self.stop();self.assertFalse(v.generation_cleanup_confirmed)
            self.assertFalse(v.generation.cleanup_confirmed);self.assertEqual(v.error_code,'generation_shutdown_unconfirmed')
    def test_generation_thread_start_failure_unwinds_already_started_control(self):
        from backend.livecue.application.synthetic_generation_worker import Thread
        original=Thread.start
        def fail_generation(thread):
            if thread.name=='LiveCueSyntheticGeneration':raise RuntimeError('synthetic-private-sentinel')
            return original(thread)
        with patch.object(Thread,'start',fail_generation):
            with self.assertRaises(ValueError):self.controller.start()
        v=self.until(lambda:(v if not (v:=self.controller.read()).worker_alive else None))
        self.assertTrue(v.session_closed_observed);self.assertTrue(v.generation_cleanup_confirmed)
        self.assertIsNone(self.provider.read());self.assertEqual(v.error_code,'worker_start_failed')
