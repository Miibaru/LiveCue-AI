from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event,current_thread
import time
import unittest
from unittest.mock import patch

import test_material_presentation as presentation_fixtures
import test_experience_interview as interview_fixtures
import test_device_audio as audio_fixtures
from backend.livecue.application.desktop_controller import DesktopController,DesktopControllerDenied,WorkerPhase
from backend.livecue.application.desktop_status import SessionPhase
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry,SessionControl
from backend.livecue.application.experience_interview import ExperienceInterview
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.interview_cards import InterviewCardProjector
from backend.livecue.domain.materials import TextFormat
from backend.livecue.domain.engines import STTSettings
from backend.livecue.application.offline_audio_ingress import OfflineAudioIngress
from backend.livecue.security.device_audio import DeviceAudioFrame,encode_device_audio,PCM_BYTES
from backend.livecue.security.pairing import DeviceScope


class DesktopReviewLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.fx=presentation_fixtures.MaterialPresentationTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.doc=self.fx.seed();self.generate('first');self.projector=PresentationCardProjector(self.fx.flow)
        self.controllers=[];self.executor=ThreadPoolExecutor(max_workers=1);self.addCleanup(self.cleanup)
        self.controller=self.new_controller()
    def tearDown(self):self.fx.tearDown()
    def cleanup(self):
        for c in self.controllers:
            c._status._session.stop()
            if c._thread is not None and c._thread.is_alive():c._thread.join(3)
            if c._thread is not None:self.assertFalse(c._thread.is_alive())
        self.executor.shutdown()
    def new_controller(self,session=None,projectors=None,**kwargs):
        c=DesktopController(session or self.fx.session,publish_interval=.05,
            review_projectors=(self.projector,) if projectors is None else projectors,**kwargs)
        self.controllers.append(c);return c
    def generate(self,id):
        self.assertEqual(self.fx.flow.run(self.fx.ticket(id),self.fx.token()).status,'completed')
        return self.fx.flow.drafts()[-1]
    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            value=predicate()
            if value:return value
            time.sleep(.002)
        self.fail('Synthetic review lifecycle timeout')
    def start(self,c=None):
        c=c or self.controller;c.start();self.until(lambda:c.read().worker_phase is WorkerPhase.RUNNING)
    def fresh(self,c=None):
        c=c or self.controller
        return self.until(lambda:(v if (v:=c.read().review_cards[0]).fresh else None))
    def hidden(self,c=None):
        c=c or self.controller;view=c.read()
        self.assertTrue(all(not v.fresh and v.card is None for v in view.review_cards));return view
    def join(self,c=None):self.assertTrue(self.executor.submit((c or self.controller).wait_stopped,3).result(4))

    def test_default_has_no_sources_and_no_implicit_generation(self):
        c=self.new_controller(projectors=());calls=self.fx.provider.calls;self.start(c)
        self.assertEqual(c.read().review_cards,());self.assertIsNone(c.read().review_cleanup_confirmed)
        self.assertEqual(self.fx.provider.calls,calls)
    def test_constructor_rejects_unbounded_duplicate_or_foreign_sources(self):
        foreign=EngineSession('synthetic-session',SimulationRegistry());self.addCleanup(foreign.stop)
        for sources in ([self.projector],(object(),),(self.projector,)*2,(self.projector,)*3):
            with self.assertRaises(DesktopControllerDenied):DesktopController(self.fx.session,review_projectors=sources)
        with self.assertRaises(DesktopControllerDenied):DesktopController(foreign,review_projectors=(self.projector,))
    def test_same_actual_session_allows_two_distinct_modes(self):
        other=ExperienceInterview(self.fx.session,encoder=interview_fixtures.encode,validator=interview_fixtures.validate)
        self.addCleanup(other.close)
        c=self.new_controller(projectors=(self.projector,InterviewCardProjector(other)));self.start(c)
        views=c.read().review_cards;self.assertEqual(tuple(v.mode for v in views),('presentation','interview'))
        self.assertTrue(views[0].fresh);self.assertIsNone(views[1].card)
    def test_constructor_and_gui_read_do_not_query_sources(self):
        with patch.object(self.fx.flow,'drafts',side_effect=AssertionError('GUI source query')):
            c=self.new_controller();self.hidden(c)
        self.start();self.fresh()
        original=self.fx.flow.drafts
        def worker_only():
            if current_thread() is self.controller._ui_thread:raise AssertionError('GUI source query')
            return original()
        snapshot=self.fx.session.snapshot
        def worker_snapshot():
            if current_thread() is self.controller._ui_thread:raise AssertionError('GUI snapshot')
            return snapshot()
        with (patch.object(self.fx.flow,'drafts',side_effect=worker_only),
                patch.object(self.fx.session,'snapshot',side_effect=worker_snapshot)):
            self.assertTrue(self.controller.read().review_cards[0].fresh)
    def test_projection_runs_on_single_controller_worker(self):
        threads=[];original=self.projector._project;calls=self.fx.provider.calls
        def record(*args):threads.append(current_thread());return original(*args)
        with patch.object(self.projector,'_project',side_effect=record):
            self.start();self.until(lambda:len(threads)>=3)
        self.assertTrue(all(t is self.controller._thread for t in threads));self.assertEqual(self.fx.provider.calls,calls)
    def test_latest_owned_draft_replaces_previous_without_new_inference(self):
        self.start();first=self.fresh();draft=self.generate('second');calls=self.fx.provider.calls
        latest=self.until(lambda:(v if (v:=self.controller.read().review_cards[0]).fresh and v.card.identity==draft.identity else None))
        self.assertGreater(latest.sequence,first.sequence);self.assertEqual(self.fx.provider.calls,calls)
    def test_worker_refreshes_age_without_reusing_status_as_card_publication(self):
        self.start();first=self.fresh();channel=self.controller._reviews[0];channel._max_age=.05
        self.until(lambda:self.controller.read().review_cards[0].sequence>=first.sequence+3)
        self.assertTrue(self.fresh().fresh)
    def test_empty_source_clears_once_without_idle_sequence_churn(self):
        self.start();self.fresh();self.fx.flow.clear_drafts();self.until(lambda:self.controller.read().review_cards[0].card is None)
        channel=self.controller._reviews[0];seq=channel.read().sequence;status_seq=self.controller.read().status.sequence
        self.until(lambda:self.controller.read().status.sequence>=status_seq+3)
        self.assertEqual(channel.read().sequence,seq)
    def test_pause_hides_and_discards_cache_before_paused_publication(self):
        self.start();self.fresh();self.controller.post(SessionControl.PAUSE,user_confirmed=True);self.hidden()
        self.until(lambda:self.controller.read().status.phase is SessionPhase.PAUSED)
        self.assertIsNone(self.controller._reviews[0]._entry)
    def test_source_edit_hides_after_context_observation(self):
        self.start();self.fresh()
        self.fx.flow.put_material('doc-1',TextFormat.DIRECT,self.doc.text,expected_revision=self.doc.revision)
        self.until(lambda:self.controller.read().status.phase is SessionPhase.PAUSED);self.hidden()
        self.assertIsNone(self.controller._reviews[0]._entry)
    def test_local_stop_cleans_before_worker_exit(self):
        self.start();self.fresh();self.controller.post(SessionControl.STOP,user_confirmed=True);self.hidden();self.join()
        view=self.hidden();self.assertEqual(view.worker_phase,WorkerPhase.EXITED);self.assertTrue(view.review_cleanup_confirmed)
        self.assertTrue(view.session_closed_observed);self.assertIsNone(self.controller._reviews[0]._entry)
    def test_external_stop_cleans_before_worker_exit(self):
        self.start();self.fresh();self.fx.session.stop();self.join()
        self.assertTrue(self.hidden().review_cleanup_confirmed)
    def test_status_failure_closes_cache_and_preserves_fixed_error(self):
        with patch.object(self.controller._status,'publish_current',side_effect=OSError('private marker')):
            self.controller.start();self.join()
        view=self.hidden();self.assertEqual(view.error_code,'status_publication_failed')
        self.assertTrue(view.review_cleanup_confirmed);self.assertNotIn('private',repr(view))
    def test_unexpected_source_exception_fails_worker_once(self):
        with patch.object(self.fx.flow,'drafts',side_effect=SystemExit('private marker')) as source:
            self.controller.start();self.join();self.assertEqual(source.call_count,1)
        view=self.hidden();self.assertEqual(view.error_code,'review_card_poll_failed');self.assertTrue(view.review_cleanup_confirmed)
    def test_rejected_draft_is_attempted_once_and_new_owned_draft_recovers(self):
        bad=self.fx.flow.drafts()[-1];original=self.projector._project;seen=[]
        def rejected(ticket,draft):
            seen.append(draft)
            if draft is bad:raise ValueError('private malformed draft')
            return original(ticket,draft)
        with patch.object(self.projector,'_project',side_effect=rejected):
            self.start();seq=self.controller.read().status.sequence
            self.until(lambda:self.controller.read().status.sequence>=seq+4);self.hidden()
            self.assertEqual(sum(d is bad for d in seen),1)
            new=self.generate('recovery');self.fresh();self.assertTrue(any(d is new for d in seen))
        self.assertEqual(sum(d is bad for d in seen),1)
    def test_copied_draft_is_not_published(self):
        copied=replace(self.fx.flow.drafts()[-1])
        with patch.object(self.fx.flow,'drafts',return_value=(copied,)):
            self.start();seq=self.controller.read().status.sequence
            self.until(lambda:self.controller.read().status.sequence>=seq+2);self.hidden()
    def test_slow_projection_does_not_block_gui_stop_or_publish_late_body(self):
        entered=Event();release=Event();original=self.projector._project
        def slow(*args):
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original(*args)
        with patch.object(self.projector,'_project',side_effect=slow):
            try:
                self.controller.start();self.assertTrue(entered.wait(2));self.hidden()
                self.controller.post(SessionControl.STOP,user_confirmed=True);self.hidden();self.assertFalse(release.is_set())
            finally:release.set()
            self.join()
        self.assertTrue(self.hidden().review_cleanup_confirmed)
    def test_start_failure_closes_empty_caches_without_backend_on_gui(self):
        with (patch('backend.livecue.application.desktop_controller.Thread.start',side_effect=RuntimeError('private')),
                patch.object(self.fx.flow,'drafts',side_effect=AssertionError('GUI backend'))):
            with self.assertRaises(DesktopControllerDenied):self.controller.start()
        view=self.hidden();self.assertEqual(view.error_code,'worker_start_failed');self.assertTrue(view.review_cleanup_confirmed)
    def test_cleanup_failure_is_unconfirmed_and_preserves_primary_error(self):
        channel=self.controller._reviews[0]
        with (patch.object(self.fx.flow,'drafts',side_effect=RuntimeError('private')),
                patch.object(channel,'close',side_effect=RuntimeError('private'))):
            self.controller.start();self.join()
        view=self.hidden();self.assertEqual(view.error_code,'review_card_poll_failed')
        self.assertEqual(view.review_error,'review_card_cleanup_failed');self.assertFalse(view.review_cleanup_confirmed)
        channel.close()
    def test_cleanup_noop_is_not_reported_confirmed(self):
        channel=self.controller._reviews[0]
        with patch.object(channel,'close',return_value=None):
            self.start();self.fresh();self.fx.session.stop();self.join()
        view=self.hidden();self.assertFalse(view.review_cleanup_confirmed)
        self.assertEqual(view.error_code,'review_card_cleanup_failed');channel.close()
    def test_pending_and_active_setting_command_hide_previous_card(self):
        self.start();self.fresh();entered=Event();release=Event();original=self.fx.session.apply_control
        def slow(*args,**kwargs):
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original(*args,**kwargs)
        with patch.object(self.fx.session,'apply_control',side_effect=slow):
            try:
                self.controller.post(SessionControl.SET_STT,settings=STTSettings(device='CPU'),user_confirmed=True)
                self.hidden();self.assertTrue(entered.wait(2));self.hidden();self.assertFalse(release.is_set())
            finally:release.set()
            self.until(lambda:self.controller.read().status.phase is SessionPhase.PAUSED)
        self.hidden()
    def test_expected_close_between_snapshot_and_drafts_is_terminal_not_poll_failure(self):
        original=self.fx.flow.drafts
        def closed():self.fx.flow.close();return original()
        with patch.object(self.fx.flow,'drafts',side_effect=closed):
            self.controller.start();self.join()
        view=self.hidden();self.assertIsNone(view.error_code);self.assertTrue(view.review_cleanup_confirmed)
        self.assertTrue(view.session_closed_observed)
    def test_rejected_draft_stays_hidden_without_idle_sequence_churn(self):
        with patch.object(self.projector,'_project',side_effect=ValueError('synthetic rejected')):
            self.start();channel=self.controller._reviews[0];seq=channel.read().sequence;status_seq=self.controller.read().status.sequence
            self.until(lambda:self.controller.read().status.sequence>=status_seq+3)
            self.assertEqual(channel.read().sequence,seq);self.hidden()
    def test_audio_and_review_share_one_worker_and_both_cleanup_on_stop(self):
        other=audio_fixtures.DeviceAudioGateTests();other.setUp();self.addCleanup(other.doCleanups)
        other.connect(frozenset({DeviceScope.AUDIO}));audio=OfflineAudioIngress(self.fx.session,other.registry)
        self.addCleanup(audio.close);state=self.fx.session.snapshot()
        frame=DeviceAudioFrame(other.connection.connection_id,'synthetic-session','frame-1','stream-1',1,0,
            state.config_revision,state.context_revision,state.epoch,b'\0'*PCM_BYTES)
        self.executor.submit(audio.start_synthetic,other.gate,frame,state,self.fx.token(),user_confirmed=True).result(4)
        self.executor.submit(audio.push_synthetic,other.gate,encode_device_audio(frame),self.fx.token()).result(4)
        c=self.new_controller(audio_ingress=audio);self.start(c);self.fresh(c)
        self.assertTrue(c.read().synthetic_audio.active);self.assertEqual(c.read().synthetic_audio.buffer.queued_frames,1)
        c.post(SessionControl.STOP,user_confirmed=True);self.join(c);view=self.hidden(c)
        self.assertTrue(view.synthetic_audio_cleanup_confirmed);self.assertTrue(view.review_cleanup_confirmed)
        self.assertEqual(audio.status().buffer.queued_frames,0);other.tearDown()
    def test_interview_source_uses_registered_facts_and_cleans_on_question_revoke(self):
        other=interview_fixtures.ExperienceInterviewTests();other.setUp();self.addCleanup(other.doCleanups);other.seed()
        self.assertEqual(other.flow.run(other.ticket(),other.token()).status,'completed')
        c=self.new_controller(other.session,(InterviewCardProjector(other.flow),));self.start(c)
        card=self.fresh(c).card;self.assertEqual(card.experiences[0].facts[0].section.value,'action')
        calls=other.provider.calls;other.flow.revoke_question()
        self.until(lambda:c.read().status.phase is SessionPhase.PAUSED);self.hidden(c)
        self.assertEqual(other.provider.calls,calls);other.tearDown()
    def test_view_repr_omits_card_bodies(self):
        self.start();card=self.fresh().card;self.assertNotIn(card.text,repr(self.controller.read()))
    def test_outer_status_revision_cannot_be_combined_with_newer_card(self):
        self.start();self.fresh();read=self.controller._status.read;outer=read()
        older=replace(outer,expected=replace(outer.expected,epoch=outer.expected.epoch-1))
        caller=current_thread();count=[0]
        def changed():
            if current_thread() is caller:
                count[0]+=1
                if count[0]==1:return older
            return read()
        with patch.object(self.controller._status,'read',side_effect=changed):
            view=self.hidden()
        self.assertEqual(view.review_cards[0].reason,'view_revision_changed')


if __name__=='__main__':unittest.main()
