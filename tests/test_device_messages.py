from dataclasses import replace
from threading import Event,Thread
import time
import unittest
from unittest.mock import patch

from backend.livecue.security.pairing import PairingRegistry,PairingDenied,DeviceScope
from backend.livecue.security.device_messages import OfflineMessageGate,DeviceMessage,DeviceMessageKind,DeviceMessageDenied
from backend.livecue.providers.contracts import Cancellation


class DeviceMessageTests(unittest.TestCase):
    def setUp(self):
        self.clock=[100.0];self.registry=PairingRegistry(clock=lambda:self.clock[0]);self.addCleanup(self.registry.close)
        self.fingerprint='a'*64;self.scopes=frozenset({DeviceScope.CONTROL,DeviceScope.RESULTS});self.network=[]
        def deny(*args,**kwargs):self.network.append(True);raise AssertionError('Network forbidden')
        for target in ('socket.socket','socket.create_connection','socket.getaddrinfo'):
            patcher=patch(target,side_effect=deny);patcher.start();self.addCleanup(patcher.stop)
        self.registry.set_lan_permission(True,user_confirmed=True)
        offer=self.registry.open_window(self.fingerprint,self.scopes,user_confirmed=True)
        pending=self.registry.request_pairing(offer.offer_id,offer.challenge,'synthetic-android',self.scopes,self.fingerprint)
        self.credential=self.registry.approve(pending,user_confirmed=True,token_ttl=10)
        self.connection=self.open_connection();self.gate=OfflineMessageGate(self.registry,self.connection,'synthetic-session');self.addCleanup(self.gate.close)
    def tearDown(self):self.assertEqual(self.network,[])
    def token(self):return Cancellation(time.monotonic()+20,time.monotonic)
    def open_connection(self,credential=None):
        c=credential or self.credential
        return self.registry.open_connection(c.token_id,c.token,c.device_id,self.fingerprint)
    def message(self,sequence=1,request_id=None,kind=DeviceMessageKind.CONTROL,payload=b'synthetic'):
        return DeviceMessage(self.connection.connection_id,'synthetic-session',request_id or f'request-{sequence}',sequence,kind,payload)
    def record(self,message=None,token=None):return self.gate.record(message or self.message(),token or self.token())

    def test_owned_connection_records_inert_metadata_without_raw_token(self):
        ack=self.record();self.assertEqual(ack.disposition,'recorded_only');self.assertEqual(ack.scope,DeviceScope.CONTROL)
        self.assertEqual(self.gate.metadata()['recorded_count'],1)
        self.assertFalse(hasattr(self.connection,'token'));self.assertNotIn(self.credential.token,repr(self.connection))
        self.assertFalse(hasattr(ack,'payload'));self.assertNotIn('synthetic',repr(ack))

    def test_copied_or_foreign_connection_handle_cannot_bind(self):
        with self.assertRaises(DeviceMessageDenied):OfflineMessageGate(self.registry,replace(self.connection),'synthetic-session')
        other=PairingRegistry(clock=lambda:100.0);self.addCleanup(other.close)
        with self.assertRaises(DeviceMessageDenied):OfflineMessageGate(other,self.connection,'synthetic-session')

    def test_only_one_consumer_can_own_connection_replay_state(self):
        with self.assertRaises(DeviceMessageDenied):OfflineMessageGate(self.registry,self.connection,'synthetic-session')
        with self.assertRaises(PairingDenied):self.registry.with_connection_access(self.connection,DeviceScope.CONTROL,lambda d,g:True)
        with self.assertRaises(PairingDenied):self.registry.close_connection(self.connection)
        self.record()

    def test_second_active_connection_is_not_silently_replacing_first(self):
        with self.assertRaises(PairingDenied):self.open_connection()
        self.record()

    def test_logical_handshake_still_requires_matching_token_and_device(self):
        self.gate.close()
        for c in (replace(self.credential,token='z'*43),replace(self.credential,device_id='other-device')):
            with self.assertRaises(PairingDenied):self.open_connection(c)
        connection=self.open_connection();self.registry.close_connection(connection)

    def test_connection_session_and_message_kind_are_checked(self):
        for message in (replace(self.message(),connection_id='0'*32),replace(self.message(),session_id='other-session'),replace(self.message(),kind='control.command')):
            with self.assertRaises(DeviceMessageDenied):self.record(message)
        self.assertEqual(self.gate.metadata()['recorded_count'],0)

    def test_required_scope_is_derived_from_kind_not_credential_claims(self):
        with self.assertRaises(DeviceMessageDenied):self.record(self.message(kind=DeviceMessageKind.AUDIO))
        self.record(self.message(kind=DeviceMessageKind.RESULTS));self.assertEqual(self.gate.metadata()['recorded_count'],1)

    def test_exact_retransmission_returns_same_ack_without_recording_twice(self):
        message=self.message();ack=self.record(message)
        self.assertIs(self.record(message),ack);self.assertIs(self.record(replace(message)),ack)
        self.assertEqual(self.gate.metadata()['recorded_count'],1)

    def test_duplicate_sequence_with_changed_body_id_or_kind_is_rejected(self):
        message=self.message();self.record(message)
        for changed in (replace(message,payload=b'changed'),replace(message,request_id='changed'),replace(message,kind=DeviceMessageKind.RESULTS)):
            with self.assertRaises(DeviceMessageDenied):self.record(changed)
        self.assertEqual(self.gate.metadata()['recorded_count'],1)

    def test_gap_and_reused_request_id_do_not_advance_state(self):
        with self.assertRaises(DeviceMessageDenied):self.record(self.message(sequence=2))
        self.record()
        with self.assertRaises(DeviceMessageDenied):self.record(self.message(sequence=2,request_id='request-1'))
        self.assertEqual(self.gate.metadata()['last_sequence'],1);self.record(self.message(sequence=2))

    def test_retransmission_cache_is_bounded_and_old_receipt_is_not_reexecuted(self):
        for i in range(1,11):self.record(self.message(sequence=i))
        self.assertEqual(self.gate.metadata()['cached_receipts'],8)
        with self.assertRaises(DeviceMessageDenied):self.record(self.message(sequence=1))
        self.assertEqual(self.gate.metadata()['recorded_count'],10)

    def test_total_request_id_budget_is_bounded(self):
        self.gate.MAX_MESSAGES=2;self.record();self.record(self.message(sequence=2))
        with self.assertRaises(DeviceMessageDenied):self.record(self.message(sequence=3))
        self.assertEqual(self.gate.metadata()['recorded_count'],2)

    def test_size_sequence_and_identifier_types_are_checked(self):
        for message in (replace(self.message(),payload=b'x'*65537),replace(self.message(),payload='text'),
                        replace(self.message(),sequence=True),replace(self.message(),sequence=0),
                        replace(self.message(),sequence=2**63),replace(self.message(),request_id='../unsafe')):
            with self.assertRaises(DeviceMessageDenied):self.record(message)
        self.assertEqual(self.gate.metadata()['recorded_count'],0)

    def test_metadata_retains_no_payload_bytes(self):
        payload=b'synthetic private marker';message=self.message(payload=payload);self.record(message)
        self.assertNotIn(payload.decode(),repr(message));self.assertNotIn(payload.decode(),repr(self.gate._state))
        self.assertFalse(any(hasattr(receipt,'payload') for receipt in self.gate._state.receipts))

    def test_revocation_prevents_new_and_cached_ack_delivery(self):
        message=self.message();self.record(message);self.registry.revoke_device(self.credential.device_id,user_confirmed=True)
        with self.assertRaises(DeviceMessageDenied):self.record(message)
        with self.assertRaises(DeviceMessageDenied):self.record(self.message(sequence=2))

    def test_expiry_is_rechecked_even_for_exact_retry(self):
        message=self.message();self.record(message);self.clock[0]=110
        with self.assertRaises(DeviceMessageDenied):self.record(message)

    def test_lan_off_on_does_not_restore_connection(self):
        self.registry.set_lan_permission(False,user_confirmed=True);self.registry.set_lan_permission(True,user_confirmed=True)
        with self.assertRaises(DeviceMessageDenied):self.record()

    def test_close_is_idempotent_and_disconnected_handle_cannot_record(self):
        self.record();self.gate.close();self.gate.close()
        self.assertEqual(self.gate.metadata()['recorded_count'],0)
        with self.assertRaises(DeviceMessageDenied):self.record()

    def test_reconnect_has_new_id_and_rejects_unchanged_old_frame(self):
        old=self.message();self.gate.close();connection=self.open_connection()
        gate=OfflineMessageGate(self.registry,connection,'synthetic-session');self.addCleanup(gate.close)
        self.assertNotEqual(connection.connection_id,old.connection_id)
        with self.assertRaises(DeviceMessageDenied):gate.record(old,self.token())
        gate.record(replace(old,connection_id=connection.connection_id),self.token())

    def test_old_gate_close_cannot_close_replacement_connection(self):
        self.gate.close();connection=self.open_connection();gate=OfflineMessageGate(self.registry,connection,'synthetic-session');self.addCleanup(gate.close)
        self.gate.close();gate.record(replace(self.message(),connection_id=connection.connection_id),self.token())

    def test_cancel_before_record_leaves_no_receipt_or_sequence_change(self):
        token=self.token();token.cancel()
        with self.assertRaises(DeviceMessageDenied):self.record(token=token)
        self.assertEqual(self.gate.metadata()['recorded_count'],0)

    def final_guard_interrupt(self,mutation):
        original=self.registry._connection_valid;calls=[]
        def interrupted(*args):
            calls.append(True)
            if len(calls)==3:mutation()
            return original(*args)
        token=self.token()
        with patch.object(self.registry,'_connection_valid',side_effect=interrupted):
            with self.assertRaises(DeviceMessageDenied):self.record(token=token)
        self.assertEqual(len(calls),3);self.assertEqual(self.gate.metadata()['recorded_count'],0)

    def test_revocation_at_final_record_fence_discards_staged_state(self):
        self.final_guard_interrupt(lambda:self.registry.revoke_device(self.credential.device_id,user_confirmed=True))

    def test_lan_off_at_final_record_fence_discards_staged_state(self):
        self.final_guard_interrupt(lambda:self.registry.set_lan_permission(False,user_confirmed=True))

    def test_expiry_at_final_record_fence_discards_staged_state(self):
        self.final_guard_interrupt(lambda:self.clock.__setitem__(0,110))

    def test_cancellation_at_final_record_fence_discards_staged_state(self):
        token=self.token();original=self.registry._connection_valid;calls=[]
        def interrupted(*args):
            calls.append(True)
            if len(calls)==3:token.cancel()
            return original(*args)
        with patch.object(self.registry,'_connection_valid',side_effect=interrupted):
            with self.assertRaises(DeviceMessageDenied):self.record(token=token)
        self.assertEqual(self.gate.metadata()['recorded_count'],0)

    def test_connection_rng_failure_does_not_create_partial_handle(self):
        self.gate.close()
        with patch('backend.livecue.security.pairing.secrets.token_hex',side_effect=OSError('synthetic secret')):
            with self.assertRaises(PairingDenied) as caught:self.open_connection()
        self.assertNotIn('secret',str(caught.exception));self.assertIsNone(self.registry._connection)

    def test_real_threads_duplicate_frame_records_once(self):
        message=self.message();accepted=[];errors=[]
        def record():
            try:accepted.append(self.record(message))
            except Exception:errors.append(True)
        threads=[Thread(target=record) for _ in range(8)]
        for thread in threads:thread.start()
        for thread in threads:thread.join(2);self.assertFalse(thread.is_alive())
        self.assertEqual(errors,[]);self.assertEqual(len(accepted),8);self.assertTrue(all(a is accepted[0] for a in accepted))
        self.assertEqual(self.gate.metadata()['recorded_count'],1)

    def test_real_thread_revoke_serializes_after_memory_record(self):
        entered=Event();release=Event();attempted=Event();done=Event();accepted=[];errors=[];original=self.registry._connection_valid;calls=[]
        def blocked(*args):
            calls.append(True)
            if len(calls)==3:
                entered.set()
                if not release.wait(2):raise RuntimeError('synthetic timeout')
            return original(*args)
        def record():
            try:accepted.append(self.record())
            except Exception:errors.append(True)
        def revoke():
            attempted.set();self.registry.revoke_device(self.credential.device_id,user_confirmed=True);done.set()
        with patch.object(self.registry,'_connection_valid',side_effect=blocked):
            recorder=Thread(target=record);recorder.start();self.assertTrue(entered.wait(2));revoker=Thread(target=revoke);revoker.start()
            try:self.assertTrue(attempted.wait(2));self.assertFalse(done.wait(.03))
            finally:release.set();recorder.join(2);revoker.join(2)
        self.assertEqual(errors,[]);self.assertEqual(len(accepted),1);self.assertTrue(done.is_set())
        with self.assertRaises(DeviceMessageDenied):self.record(self.message(sequence=2))


if __name__=='__main__':unittest.main()
