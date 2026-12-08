"""Real logical permissions and worker execution; synthetic data, no sockets."""
from dataclasses import replace
from threading import Event
import json
import time
import unittest
from unittest.mock import patch

import test_remote_control as fixtures
from backend.livecue.application.api_control_worker import APIControlWorker, APIControlDenied
from backend.livecue.security.pairing import DeviceScope


class APIControlWorkerTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.RemoteControlTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.worker=APIControlWorker(self.fx.dispatcher,self.fx.fx.gate);self.addCleanup(self.cleanup)

    def tearDown(self):self.fx.tearDown()

    def cleanup(self):
        self.worker.close();self.assertTrue(self.worker.wait_stopped(3))

    def until(self,predicate):
        deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            if value:=predicate():return value
            time.sleep(.002)
        self.fail('Synthetic API worker timeout')

    def outcome(self,ticket):return self.until(lambda:self.worker.take(ticket))

    def test_constructor_and_cold_close_do_not_execute_or_own_gate_cleanup(self):
        self.assertFalse(self.worker.metadata()['started'])
        self.assertFalse(self.worker.metadata()['running'])
        self.worker.close()
        self.assertTrue(self.worker.wait_stopped(0))
        self.assertFalse(self.fx.fx.gate.metadata()['closed'])

    def test_start_requires_explicit_action_and_cannot_restart(self):
        with self.assertRaises(APIControlDenied):self.worker.submit(self.fx.wire())
        self.worker.start()
        with self.assertRaises(APIControlDenied):self.worker.start()
        self.assertEqual(self.outcome(self.worker.submit(self.fx.wire())).status,'completed')
        self.assertFalse(self.fx.session.snapshot().paused)

    def test_server_capability_identity_and_single_transport(self):
        self.worker.start()
        with self.assertRaises(APIControlDenied):self.worker.claim_transport(object())
        self.worker.claim_transport(self.worker.capability)
        with self.assertRaises(APIControlDenied):self.worker.claim_transport(self.worker.capability)

    def test_current_authorization_is_worker_only_and_has_no_recorded_message(self):
        self.worker.start()
        result=self.outcome(self.worker.authorize())
        self.assertEqual(result.status,'authorized')
        self.assertEqual(self.fx.fx.gate.metadata()['recorded_count'],0)

    def test_invalid_or_noncontrol_wire_is_not_admitted(self):
        self.worker.start()
        noncontrol=json.loads(self.fx.wire());noncontrol.update(type='results.subscribe',payload={'events':['session.state']})
        for wire in (b'bad',b'x'*16385,json.dumps(noncontrol).encode(),self.fx.wire().decode()):
            with self.assertRaises(APIControlDenied):self.worker.submit(wire)
        self.assertEqual(self.worker.metadata()['records'],0)

    def test_copied_ticket_cannot_take_owned_result(self):
        self.worker.start();ticket=self.worker.submit(self.fx.wire())
        with self.assertRaises(APIControlDenied):self.worker.take(replace(ticket))
        self.assertEqual(self.outcome(ticket).status,'completed')

    def test_retransmission_preserves_session_global_dedup(self):
        self.worker.start();wire=self.fx.wire()
        with patch.object(self.fx.session,'apply_control',wraps=self.fx.session.apply_control) as apply:
            self.assertEqual(self.outcome(self.worker.submit(wire)).status,'completed')
            self.assertEqual(self.outcome(self.worker.submit(wire)).status,'completed')
            self.assertEqual(apply.call_count,1)
        self.assertEqual(self.fx.fx.gate.metadata()['recorded_count'],1)

    def test_stale_expected_state_is_rejected_without_mutation(self):
        wire=self.fx.wire();self.fx.session.pause();state=self.fx.session.snapshot()
        self.worker.start();result=self.outcome(self.worker.submit(wire))
        self.assertEqual(result.status,'rejected');self.assertEqual(self.fx.session.snapshot(),state)

    def test_expired_or_revoked_connection_cannot_authorize(self):
        self.fx.fx.clock[0]=111;self.worker.start()
        self.until(lambda:self.worker.metadata()['exited'])
        with self.assertRaises(APIControlDenied):self.worker.authorize()
        with self.assertRaises(APIControlDenied):self.worker.submit(self.fx.wire())
        self.assertTrue(self.worker.metadata()['permission_lost'])
        self.assertTrue(self.fx.session.snapshot().paused)

    def test_close_cancels_active_before_final_mutation_and_discards_pending(self):
        entered=Event();release=Event();dispatch=self.fx.dispatcher.dispatch
        def blocked(*args):
            entered.set()
            if not release.wait(3):raise RuntimeError('synthetic timeout')
            return dispatch(*args)
        self.worker.start()
        with patch.object(self.fx.dispatcher,'dispatch',side_effect=blocked):
            try:
                active=self.worker.submit(self.fx.wire());self.assertTrue(entered.wait(2))
                pending=self.worker.submit(self.fx.wire(sequence=2,request_id='r2'))
                self.worker.close()
            finally:release.set()
            self.assertTrue(self.worker.wait_stopped(3))
        self.assertEqual(self.outcome(pending).status,'discarded')
        self.assertEqual(self.outcome(active).status,'denied')
        self.assertTrue(self.fx.session.snapshot().paused)
        self.assertTrue(self.worker.metadata()['cleanup_confirmed'])
        self.assertTrue(self.fx.fx.gate.metadata()['closed'])

    def test_revoke_while_queued_is_rechecked_before_execution(self):
        entered=Event();release=Event();dispatch=self.fx.dispatcher.dispatch
        def blocked(*args):
            entered.set()
            if not release.wait(3):raise RuntimeError('synthetic timeout')
            return dispatch(*args)
        self.worker.start()
        with patch.object(self.fx.dispatcher,'dispatch',side_effect=blocked):
            try:
                ticket=self.worker.submit(self.fx.wire());self.assertTrue(entered.wait(2))
                self.fx.fx.registry.revoke_device('synthetic-android',user_confirmed=True)
            finally:release.set()
            self.assertEqual(self.outcome(ticket).status,'denied')
        self.assertTrue(self.fx.session.snapshot().paused)

    def test_full_queue_still_admits_stop_with_authenticated_sequence_preserved(self):
        entered=Event();release=Event();dispatch=self.fx.dispatcher.dispatch
        def blocked(*args):
            entered.set()
            if not release.wait(3):raise RuntimeError('synthetic timeout')
            return dispatch(*args)
        initial=self.fx.session.snapshot()
        wires=[self.fx.wire(sequence=i,request_id=f'r{i}',expected=initial) for i in range(1,10)]
        stop=self.fx.wire('session.stop',sequence=10,request_id='stop',expected=initial)
        self.worker.start()
        with patch.object(self.fx.dispatcher,'dispatch',side_effect=blocked):
            try:
                self.worker.submit(wires[0]);self.assertTrue(entered.wait(2))
                for wire in wires[1:]:self.worker.submit(wire)
                with self.assertRaises(APIControlDenied):self.worker.submit(self.fx.wire(sequence=11,request_id='overflow',expected=initial))
                ticket=self.worker.submit(stop)
            finally:release.set()
            self.assertEqual(self.outcome(ticket).status,'completed')
        self.assertTrue(self.fx.session.snapshot().closed)
        self.assertTrue(self.worker.wait_stopped(3))

    def test_completed_record_budget_has_reserved_stop_slot(self):
        self.worker.start()
        for i in range(1,17):
            self.worker.submit(self.fx.wire('session.pause',sequence=i,request_id=f'r{i}'))
            self.until(lambda:self.worker.metadata()['outcomes']==i)
        self.assertEqual(self.worker.metadata()['records'],16)
        with self.assertRaises(APIControlDenied):self.worker.submit(self.fx.wire(sequence=17,request_id='overflow'))
        ticket=self.worker.submit(self.fx.wire('session.stop',sequence=17,request_id='stop'))
        self.assertEqual(self.outcome(ticket).status,'completed')
        self.assertLessEqual(self.worker.metadata()['records'],17)
        self.assertEqual(len(self.worker.drain_results()),16)

    def test_outcomes_do_not_contain_credentials_body_or_snapshot(self):
        self.worker.start();ticket=self.worker.submit(self.fx.wire());result=self.outcome(ticket)
        self.assertFalse(hasattr(result,'snapshot'))
        self.assertFalse(hasattr(result,'wire'))
        text=repr(result)+repr(self.worker.metadata())
        self.assertNotIn(self.fx.fx.credential.token,text)
        self.assertNotIn(self.fx.fx.connection.connection_id,text)

    def test_cleanup_failure_is_not_confirmed_or_exposed(self):
        self.worker.start()
        with patch.object(self.fx.fx.gate,'close',side_effect=RuntimeError('synthetic-private')):
            self.worker.close();self.assertTrue(self.worker.wait_stopped(3))
        self.assertTrue(self.worker.metadata()['failed'])
        self.assertFalse(self.worker.metadata()['cleanup_confirmed'])
        self.assertNotIn('synthetic-private',repr(self.worker.metadata()))

    def test_unexpected_dispatch_failure_is_terminal_without_retry(self):
        self.worker.start()
        with patch.object(self.fx.dispatcher,'dispatch',side_effect=RuntimeError('synthetic-private')) as dispatch:
            result=self.outcome(self.worker.submit(self.fx.wire()))
            self.assertEqual(result.status,'error')
            self.assertTrue(self.worker.wait_stopped(3));self.assertEqual(dispatch.call_count,1)
        self.assertNotIn('synthetic-private',repr(result))
