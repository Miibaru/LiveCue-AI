from concurrent.futures import ThreadPoolExecutor
from threading import Event,current_thread
import json
import time
import unittest
from unittest.mock import patch
import test_remote_control as fixtures
from backend.livecue.application.api_control_worker import APIControlWorker,APIControlDenied
from backend.livecue.application.synthetic_session_publication import SyntheticSessionStatePublisher


class APISessionStateTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.RemoteControlTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.clock=[100.0];self.pub=SyntheticSessionStatePublisher(self.fx.session,self.fx.fx.registry,synthetic_mode=True,clock=lambda:self.clock[0])
        self.worker=APIControlWorker(self.fx.dispatcher,self.fx.fx.gate,publication=self.pub);self.addCleanup(self.cleanup)
    def cleanup(self):
        self.worker.close();self.assertTrue(self.worker.wait_stopped(3));self.pub.close()
    def tearDown(self):self.fx.tearDown()
    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            if value:=predicate():return value
            time.sleep(.002)
        self.fail('synthetic API state timeout')
    def wire(self,sequence=1):
        return json.dumps(dict(protocol_version=1,type='results.subscribe',connection_id=self.fx.fx.connection.connection_id,
            session_id='synthetic-session',request_id='state-'+str(sequence),sequence=sequence,payload=dict(events=['session.state']))).encode()
    def start(self):
        self.pub.allow(user_confirmed=True);self.worker.start();t=self.worker.authorize()
        self.assertEqual(self.until(lambda:self.worker.take(t)).status,'authorized')
    def prepared(self):
        self.start();t=self.worker.submit(self.wire());self.assertEqual(self.until(lambda:self.worker.take(t)).status,'completed');return t
    def delivered(self):
        self.assertTrue(self.worker.request_state_delivery());self.until(lambda:self.worker.metadata()['state_ready'])
        return self.worker.take_state_delivery()
    def test_default_worker_no_publication_and_cold_optional_does_not_start(self):
        w=APIControlWorker(self.fx.dispatcher,self.fx.fx.gate)
        with self.assertRaises(APIControlDenied):w.submit(self.wire())
        self.assertFalse(self.worker.metadata()['started']);self.assertIsNone(self.worker.take_state_delivery())
        self.assertFalse(self.worker.request_state_delivery())
    def test_owned_prepare_release_and_metadata_only_event_loop_surface(self):
        self.start();owner=current_thread();seen=[]
        def wrap(name,fn):
            def call(*a,**k):
                self.assertIs(current_thread(),self.worker._thread);self.assertIsNot(current_thread(),owner);seen.append(name);return fn(*a,**k)
            return call
        with patch.object(self.pub,'prepare',side_effect=wrap('prepare',self.pub.prepare)),\
                patch.object(self.pub,'release',side_effect=wrap('release',self.pub.release)),\
                patch.object(self.fx.session,'snapshot',side_effect=wrap('snapshot',self.fx.session.snapshot)):
            t=self.worker.submit(self.wire());self.assertEqual(self.until(lambda:self.worker.take(t)).status,'completed')
            delivery=self.delivered();row=json.loads(delivery.wire)
        self.assertEqual(row['protocol_version'],1);self.assertEqual(row['type'],'session.state')
        self.assertIs(delivery.ticket,t);self.assertEqual(row['request_sequence'],1);self.assertNotEqual(row['request_sequence'],t.sequence)
        self.assertEqual(len(row),14);self.assertEqual(seen.count('prepare'),1);self.assertEqual(seen.count('release'),1)
        self.assertNotIn('synthetic-session',repr(delivery));self.assertIsNone(self.worker.take_state_delivery())
        self.assertFalse(self.worker.metadata()['state_pending'])
    def test_only_one_state_reservation_and_emergency_stop_after_prepare(self):
        self.prepared()
        with self.assertRaises(APIControlDenied):self.worker.submit(self.wire(2))
        stop=self.worker.submit(self.fx.wire('session.stop',sequence=2,request_id='stop'))
        result=self.until(lambda:self.worker.take(stop));self.assertTrue(result.terminal)
        self.assertTrue(self.fx.session.snapshot().closed);self.assertIsNone(self.worker.take_state_delivery())
        self.until(lambda:self.worker.metadata()['cleanup_confirmed']);self.assertFalse(self.pub.metadata()['pending'])
    def test_close_before_final_handoff_clears_state_and_actual_worker(self):
        self.prepared();self.worker.close();self.assertTrue(self.worker.wait_stopped(3))
        self.assertIsNone(self.worker.take_state_delivery());self.assertFalse(self.pub.metadata()['pending'])
        self.assertFalse(self.fx.session.snapshot().closed)
    def test_revoke_before_release_yields_no_state(self):
        self.prepared();self.fx.fx.registry.revoke_device(self.fx.fx.credential.device_id,user_confirmed=True)
        self.worker.request_state_delivery();self.until(lambda:self.worker.metadata()['exited'])
        self.assertIsNone(self.worker.take_state_delivery());self.assertTrue(self.worker.metadata()['permission_lost'])
    def test_context_change_after_completed_keeps_frozen_state_and_connection(self):
        self.prepared();before=self.fx.session.snapshot();self.fx.session.update_context(expected_revision=before.context_revision)
        row=json.loads(self.delivered().wire)
        self.assertEqual(row['context_revision'],before.context_revision)
        self.assertFalse(self.worker.metadata()['state_failed']);self.assertTrue(self.worker.metadata()['accepting'])
        ticket=self.worker.submit(self.wire(2));self.assertEqual(self.until(lambda:self.worker.take(ticket)).status,'completed')
        self.assertEqual(json.loads(self.delivered().wire)['context_revision'],before.context_revision+1)
    def test_context_race_between_prepare_and_release_discards_only_sync_request(self):
        self.start();release=self.pub.release
        def changed(*a,**k):
            self.fx.session.update_context(expected_revision=self.fx.session.snapshot().context_revision)
            return release(*a,**k)
        with patch.object(self.pub,'release',side_effect=changed):
            ticket=self.worker.submit(self.wire())
            self.assertEqual(self.until(lambda:self.worker.take(ticket)).status,'discarded')
        self.assertTrue(self.worker.metadata()['accepting']);self.assertFalse(self.worker.metadata()['state_failed'])
        self.assertFalse(self.worker.metadata()['state_pending'])
        ticket=self.worker.submit(self.wire(2));self.assertEqual(self.until(lambda:self.worker.take(ticket)).status,'completed')
        self.assertTrue(self.delivered().wire)
    def test_local_policy_withdrawal_before_release_yields_no_state(self):
        self.prepared();self.pub.disable();self.worker.request_state_delivery();self.until(lambda:self.worker.metadata()['exited'])
        self.assertTrue(self.worker.metadata()['state_failed']);self.assertIsNone(self.worker.take_state_delivery())
    def test_local_policy_expiry_after_worker_handoff_purges_transport_slot(self):
        self.prepared();self.worker.request_state_delivery();self.until(lambda:self.worker.metadata()['state_ready'])
        self.clock[0]=160;self.assertIsNone(self.worker.take_state_delivery())
        self.until(lambda:self.worker.metadata()['exited']);self.assertTrue(self.worker.metadata()['state_failed'])
    def test_stop_after_worker_handoff_purges_transport_slot(self):
        self.prepared();self.worker.request_state_delivery();self.until(lambda:self.worker.metadata()['state_ready'])
        stop=self.worker.submit(self.fx.wire('session.stop',sequence=2,request_id='stop'))
        self.assertIsNone(self.worker.take_state_delivery());self.assertTrue(self.until(lambda:self.worker.take(stop)).terminal)
    def test_stop_while_state_prepare_active_preserves_authenticated_fifo(self):
        self.start();entered=Event();release=Event();prepare=self.pub.prepare
        def hold(*a,**k):entered.set();release.wait(2);return prepare(*a,**k)
        with patch.object(self.pub,'prepare',side_effect=hold):
            state=self.worker.submit(self.wire())
            try:
                self.assertTrue(entered.wait(1));stop=self.worker.submit(self.fx.wire('session.stop',sequence=2,request_id='stop'))
            finally:release.set()
            self.assertEqual(self.until(lambda:self.worker.take(state)).status,'discarded')
            self.assertTrue(self.until(lambda:self.worker.take(stop)).terminal)
        self.assertTrue(self.fx.session.snapshot().closed);self.assertIsNone(self.worker.take_state_delivery())
    def test_bytes_are_frozen_before_completed_but_transport_slot_waits_for_request(self):
        self.prepared();time.sleep(.03);self.assertFalse(self.worker.metadata()['state_ready'])
        self.assertFalse(self.pub.metadata()['pending']);self.assertIsNotNone(self.worker._state_wire)
        self.assertIsNone(self.worker.take_state_delivery())
        self.assertTrue(self.delivered().wire)
    def test_result_delivery_can_repeat_with_new_nonce_after_consumption(self):
        self.prepared();first=json.loads(self.delivered().wire);self.fx.session.resume()
        t=self.worker.submit(self.wire(2));self.assertEqual(self.until(lambda:self.worker.take(t)).status,'completed')
        second=json.loads(self.delivered().wire);self.assertFalse(second['paused']);self.assertGreater(second['epoch'],first['epoch'])
        self.assertEqual(second['publication_sequence'],2);self.assertEqual(self.fx.provider.calls,0)

    def test_cancelled_queued_state_does_not_leave_reservation_or_replay_gap_alive(self):
        self.start();entered=Event();release=Event();authorize=self.fx.fx.gate.with_current_access
        def hold(*a,**k):entered.set();release.wait(2);return authorize(*a,**k)
        with patch.object(self.fx.fx.gate,'with_current_access',side_effect=hold):
            self.worker._wake.set()
            try:
                self.assertTrue(entered.wait(1));ticket=self.worker.submit(self.wire())
                with self.worker._lock:self.worker._pending[0].cancellation.cancel()
            finally:release.set()
            self.assertEqual(self.until(lambda:self.worker.take(ticket)).status,'discarded')
        self.assertFalse(self.worker.metadata()['state_failed']);self.assertFalse(self.worker.metadata()['state_pending'])
        self.assertEqual(self.fx.fx.gate.metadata()['last_sequence'],1);self.assertIsNone(self.worker.take_state_delivery())
        wire=json.loads(self.wire(2));wire['request_id']='state-recovered'
        following=self.worker.submit(json.dumps(wire).encode())
        self.assertEqual(self.until(lambda:self.worker.take(following)).status,'completed')
        self.assertTrue(self.delivered().wire);self.assertFalse(self.worker.metadata()['exited'])

    def test_stop_during_final_state_release_cancels_state_but_executes_stop(self):
        self.start();entered=Event();release=Event();handoff=self.pub.release
        def hold(*a,**k):entered.set();release.wait(2);return handoff(*a,**k)
        with patch.object(self.pub,'release',side_effect=hold):
            state=self.worker.submit(self.wire())
            try:
                self.assertTrue(entered.wait(1));stop=self.worker.submit(self.fx.wire('session.stop',sequence=2,request_id='stop'))
            finally:release.set()
            result=self.until(lambda:self.worker.take(stop));self.assertTrue(result.terminal)
            self.assertEqual(self.until(lambda:self.worker.take(state)).status,'discarded')
        self.assertTrue(self.fx.session.snapshot().closed);self.assertFalse(self.worker.metadata()['state_failed'])
        self.assertIsNone(self.worker.take_state_delivery())

    def test_idle_policy_withdrawal_after_consumed_state_closes_connection_not_session(self):
        self.prepared();self.assertTrue(self.delivered().wire);self.pub.disable()
        self.until(lambda:self.worker.metadata()['exited']);self.assertTrue(self.worker.metadata()['state_failed'])
        self.assertTrue(self.worker.metadata()['cleanup_confirmed']);self.assertFalse(self.fx.session.snapshot().closed)
