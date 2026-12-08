from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event,Thread,current_thread
import unittest
from unittest.mock import patch

from backend.livecue.application.engine_session import EngineSession,SimulationRegistry,SessionControl
from backend.livecue.application.session_control_mailbox import SessionControlMailbox,ControlMailboxDenied
from backend.livecue.domain.engines import STTSettings,LLMSettings,LLMEngine
from backend.livecue.providers.fakes import FakeLLMProvider


class SessionControlMailboxTests(unittest.TestCase):
    def setUp(self):
        self.provider=FakeLLMProvider(LLMEngine.LLAMA_CPP_GEMMA)
        self.session=EngineSession('synthetic-session',SimulationRegistry(llm=(self.provider,)))
        self.addCleanup(self.session.stop);self.box=SessionControlMailbox(self.session);self.initial=self.session.snapshot()
        self.executor=ThreadPoolExecutor(max_workers=1);self.addCleanup(self.executor.shutdown)
    def submit(self,action,expected=None,settings=None):
        return self.box.submit(action,expected or self.session.snapshot(),settings=settings,user_confirmed=True)
    def execute(self):return self.executor.submit(self.box.execute_next).result(2)

    def test_submit_and_drain_do_not_call_backend_or_provider_on_ui_thread(self):
        with patch.object(self.session,'apply_control',side_effect=AssertionError('Backend on UI')),patch.object(self.session,'snapshot',side_effect=AssertionError('Backend query on UI')):
            ticket=self.box.submit(SessionControl.RESUME,self.initial,user_confirmed=True)
            self.assertEqual(self.box.drain_results(),());self.assertEqual(self.box.pending_count,1)
        self.assertEqual(self.execute(),ticket);result,=self.box.drain_results()
        self.assertEqual(result.status,'completed');self.assertFalse(result.snapshot.paused);self.assertEqual(self.provider.calls,0)

    def test_execution_on_creator_ui_thread_is_denied_without_dequeue(self):
        self.submit(SessionControl.RESUME)
        with self.assertRaises(ControlMailboxDenied):self.box.execute_next()
        self.assertEqual(self.box.pending_count,1);self.assertTrue(self.session.snapshot().paused)

    def test_explicit_user_action_and_typed_commands_are_required(self):
        with self.assertRaises(ControlMailboxDenied):self.box.submit(SessionControl.RESUME,self.initial)
        with self.assertRaises(ControlMailboxDenied):self.box.submit('resume',self.initial,user_confirmed=True)
        with self.assertRaises(ControlMailboxDenied):self.submit(SessionControl.RESUME,replace(self.initial,session_id='other'))
        self.assertEqual(self.box.pending_count,0)

    def test_secret_or_arbitrary_payload_is_not_a_settings_object(self):
        for action,value in [(SessionControl.SET_STT,{'api_key':'synthetic'}),(SessionControl.SET_LLM,STTSettings()),(SessionControl.PAUSE,LLMSettings())]:
            with self.assertRaises(ControlMailboxDenied):self.submit(action,settings=value)
        self.assertEqual(self.box.pending_count,0)

    def test_stale_queued_resume_is_rejected_after_context_change(self):
        self.submit(SessionControl.RESUME);self.session.update_context(expected_revision=1);self.execute()
        result,=self.box.drain_results();self.assertEqual(result.status,'rejected');self.assertTrue(self.session.snapshot().paused)

    def test_only_first_of_two_state_changing_commands_from_same_snapshot_applies(self):
        self.submit(SessionControl.RESUME,self.initial);self.submit(SessionControl.SET_STT,self.initial,STTSettings(device='CPU'))
        self.execute();self.execute();results=self.box.drain_results()
        self.assertEqual([r.status for r in results],['completed','rejected'])
        self.assertEqual(self.session.snapshot().settings.stt,self.initial.settings.stt)

    def test_stt_change_preserves_llm_and_pauses_without_provider_admission(self):
        self.submit(SessionControl.SET_STT,settings=STTSettings(device='CPU'));self.execute();result,=self.box.drain_results()
        self.assertEqual(result.snapshot.settings.llm,self.initial.settings.llm)
        self.assertEqual(result.snapshot.settings.stt.device,'CPU');self.assertTrue(result.snapshot.paused);self.assertEqual(self.provider.calls,0)

    def test_llm_change_preserves_stt_and_is_not_cloud_call_permission(self):
        setting=LLMSettings(LLMEngine.GEMINI,'synthetic-model','fixed-revision','cloud')
        self.submit(SessionControl.SET_LLM,settings=setting);self.execute();result,=self.box.drain_results()
        self.assertEqual(result.snapshot.settings.stt,self.initial.settings.stt)
        self.assertEqual(result.snapshot.settings.llm,setting);self.assertTrue(result.snapshot.paused);self.assertEqual(self.provider.calls,0)

    def test_pending_capacity_rejects_excess_without_overwriting(self):
        tickets=[self.submit(SessionControl.SET_STT,self.initial,self.initial.settings.stt) for _ in range(8)]
        with self.assertRaises(ControlMailboxDenied):self.submit(SessionControl.RESUME)
        for _ in range(8):self.execute()
        self.assertEqual([r.ticket for r in self.box.drain_results()],tickets)

    def test_undrained_results_also_apply_backpressure(self):
        for _ in range(16):self.submit(SessionControl.SET_STT,self.initial,self.initial.settings.stt);self.execute()
        with self.assertRaises(ControlMailboxDenied):self.submit(SessionControl.RESUME)
        self.assertEqual(len(self.box.drain_results()),16)
        self.submit(SessionControl.RESUME);self.execute();self.assertFalse(self.session.snapshot().paused)

    def test_stop_has_reserved_slot_even_with_full_results(self):
        for _ in range(16):self.submit(SessionControl.SET_STT,self.initial,self.initial.settings.stt);self.execute()
        stop=self.submit(SessionControl.STOP);self.execute();results=self.box.drain_results()
        self.assertEqual(len(results),17);self.assertEqual(results[-1].ticket,stop);self.assertTrue(self.session.snapshot().closed)

    def test_stop_supersedes_full_pending_queue_and_runs_first(self):
        prior=[self.submit(SessionControl.RESUME,self.initial) for _ in range(8)]
        stop=self.submit(SessionControl.STOP);cancelled=self.box.drain_results()
        self.assertEqual([r.ticket for r in cancelled],prior)
        self.assertTrue(all(r.status=='discarded' and r.snapshot is None for r in cancelled))
        self.assertEqual(self.box.pending_count,1);self.assertEqual(self.execute(),stop);self.assertTrue(self.session.snapshot().closed)

    def test_stale_stop_wins_over_context_and_settings_revisions(self):
        self.session.update_context(expected_revision=1);self.session.update_stt(STTSettings(device='CPU'),expected_revision=1)
        self.submit(SessionControl.STOP,self.initial);self.execute();result,=self.box.drain_results()
        self.assertEqual(result.status,'completed');self.assertTrue(result.snapshot.closed)

    def test_repeated_stop_is_coalesced_and_no_resume_is_admitted_afterward(self):
        first=self.submit(SessionControl.STOP);self.assertIs(self.submit(SessionControl.STOP),first)
        with self.assertRaises(ControlMailboxDenied):self.submit(SessionControl.RESUME)
        self.execute();self.box.drain_results();self.assertIs(self.submit(SessionControl.STOP),first)
        self.assertEqual(self.box.pending_count,0);self.assertTrue(self.box.stop_requested)

    def test_single_dedicated_worker_is_bound_by_thread_object(self):
        self.execute();errors=[]
        def other():
            try:self.box.execute_next()
            except ControlMailboxDenied:errors.append(True)
        thread=Thread(target=other);thread.start();thread.join(2)
        self.assertFalse(thread.is_alive());self.assertEqual(errors,[True])

    def test_pending_and_result_buffers_remain_accessible_during_backend_work(self):
        entered=Event();release=Event();apply=self.session.apply_control
        def blocked(*args,**kwargs):
            entered.set()
            if not release.wait(2):raise RuntimeError('synthetic timeout')
            return apply(*args,**kwargs)
        self.submit(SessionControl.RESUME,self.initial)
        with patch.object(self.session,'apply_control',side_effect=blocked):
            running=self.executor.submit(self.box.execute_next)
            try:
                self.assertTrue(entered.wait(2));stop=self.submit(SessionControl.STOP,self.initial)
                self.assertEqual(self.box.drain_results(),());self.assertTrue(self.box.stop_requested);self.assertEqual(self.box.pending_count,1)
            finally:release.set()
            running.result(2)
        self.assertEqual(self.execute(),stop);self.assertTrue(self.session.snapshot().closed)

    def test_backend_exception_is_sanitized_and_consumed_without_retry(self):
        ticket=self.submit(SessionControl.RESUME)
        with patch.object(self.session,'apply_control',side_effect=RuntimeError('synthetic secret path/body')):self.execute()
        result,=self.box.drain_results();self.assertEqual((result.status,result.code),('error','session_control_failed'))
        self.assertEqual(result.ticket,ticket);self.assertNotIn('secret',repr(result));self.assertIsNone(self.execute())

    def test_backend_rejection_does_not_echo_value_error_text(self):
        self.submit(SessionControl.RESUME)
        with patch.object(self.session,'apply_control',side_effect=ValueError('synthetic private')):self.execute()
        result,=self.box.drain_results();self.assertEqual(result.status,'rejected');self.assertNotIn('private',repr(result))

    def test_sequence_has_a_reserved_terminal_stop_number(self):
        self.box._sequence=self.box.MAX_SEQUENCE-1
        with self.assertRaises(ControlMailboxDenied):self.submit(SessionControl.RESUME)
        ticket=self.submit(SessionControl.STOP);self.assertEqual(ticket.sequence,self.box.MAX_SEQUENCE)
        self.execute();self.assertTrue(self.session.snapshot().closed)

    def test_parallel_submissions_never_exceed_capacity_or_duplicate_sequence(self):
        accepted=[];rejected=[];threads=[]
        def offer():
            try:accepted.append(self.box.submit(SessionControl.RESUME,self.initial,user_confirmed=True))
            except ControlMailboxDenied:rejected.append(True)
        for _ in range(20):threads.append(Thread(target=offer))
        for thread in threads:thread.start()
        for thread in threads:thread.join(2);self.assertFalse(thread.is_alive())
        self.assertEqual((len(accepted),len(rejected)),(8,12));self.assertEqual(len({t.sequence for t in accepted}),8)

    def test_backend_executes_in_worker_thread_and_pause_is_current_state_guarded(self):
        seen=[];apply=self.session.apply_control
        def record(*args,**kwargs):seen.append(current_thread());return apply(*args,**kwargs)
        self.submit(SessionControl.RESUME)
        with patch.object(self.session,'apply_control',side_effect=record):self.execute()
        self.assertIsNot(seen[0],current_thread());self.box.drain_results()
        self.submit(SessionControl.PAUSE);self.execute();result,=self.box.drain_results();self.assertTrue(result.snapshot.paused)

    def test_terminal_backend_failure_is_visible_and_does_not_resume_session(self):
        self.submit(SessionControl.STOP)
        with patch.object(self.session,'apply_control',side_effect=OSError('synthetic stop failure')):self.execute()
        result,=self.box.drain_results();self.assertEqual(result.status,'error');self.assertTrue(self.box.stop_requested)
        with self.assertRaises(ControlMailboxDenied):self.submit(SessionControl.RESUME)
        self.assertFalse(self.session.snapshot().closed)


if __name__=='__main__':unittest.main()
