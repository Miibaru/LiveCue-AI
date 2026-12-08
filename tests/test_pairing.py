from dataclasses import replace
from threading import Event,Thread
import unittest
from unittest.mock import patch

from backend.livecue.security.pairing import PairingRegistry,PairingDenied,DeviceScope


class PairingTests(unittest.TestCase):
    def setUp(self):
        self.clock=[100.0];self.registry=PairingRegistry(clock=lambda:self.clock[0]);self.addCleanup(self.registry.close)
        self.fingerprint='a'*64;self.scopes=frozenset({DeviceScope.CONTROL,DeviceScope.RESULTS});self.network=[]
        def deny(*args,**kwargs):self.network.append(True);raise AssertionError('Network forbidden')
        for target in ('socket.socket','socket.create_connection','socket.getaddrinfo'):
            patcher=patch(target,side_effect=deny);patcher.start();self.addCleanup(patcher.stop)
    def tearDown(self):self.assertEqual(self.network,[])
    def offer(self,**kwargs):
        self.registry.set_lan_permission(True,user_confirmed=True)
        return self.registry.open_window(self.fingerprint,self.scopes,user_confirmed=True,**kwargs)
    def request(self,offer=None,device='synthetic-android',scopes=None):
        offer=offer or self.offer()
        return self.registry.request_pairing(offer.offer_id,offer.challenge,device,scopes or self.scopes,self.fingerprint)
    def credential(self,**kwargs):return self.registry.approve(self.request(),user_confirmed=True,**kwargs)
    def access(self,credential,scope=DeviceScope.CONTROL,device=None,fingerprint=None,token=None):
        return self.registry.check_access(credential.token_id,token or credential.token,device or credential.device_id,scope,fingerprint or self.fingerprint)

    def test_default_lan_permission_is_off_and_open_requires_local_action(self):
        self.assertFalse(self.registry.lan_permission)
        with self.assertRaises(PairingDenied):self.registry.open_window(self.fingerprint,self.scopes,user_confirmed=True)
        with self.assertRaises(PairingDenied):self.registry.set_lan_permission(True)
        with self.assertRaises(PairingDenied):self.registry.set_lan_permission(1,user_confirmed=True)
        self.registry.set_lan_permission(True,user_confirmed=True)
        with self.assertRaises(PairingDenied):self.registry.open_window(self.fingerprint,self.scopes)

    def test_valid_offer_and_claim_do_not_issue_token_without_local_approval(self):
        pending=self.request();self.assertIsNone(self.registry._grant)
        with self.assertRaises(PairingDenied):self.registry.approve(pending)
        credential=self.registry.approve(pending,user_confirmed=True)
        self.assertEqual(self.access(credential).scope,DeviceScope.CONTROL)

    def test_one_use_registration_challenge_and_owned_approval(self):
        offer=self.offer();pending=self.request(offer)
        with self.assertRaises(PairingDenied):self.request(offer)
        with self.assertRaises(PairingDenied):self.registry.approve(replace(pending),user_confirmed=True)
        credential=self.registry.approve(pending,user_confirmed=True);self.access(credential)
        with self.assertRaises(PairingDenied):self.registry.approve(pending,user_confirmed=True)

    def test_other_registry_cannot_approve_same_pending_fields(self):
        pending=self.request();other=PairingRegistry(clock=lambda:self.clock[0]);self.addCleanup(other.close)
        other.set_lan_permission(True,user_confirmed=True)
        with self.assertRaises(PairingDenied):other.approve(pending,user_confirmed=True)

    def test_opening_new_window_invalidates_previous_window_and_pending(self):
        old=self.offer();new=self.offer()
        with self.assertRaises(PairingDenied):self.request(old)
        pending=self.request(new);self.offer()
        with self.assertRaises(PairingDenied):self.registry.approve(pending,user_confirmed=True)

    def test_client_can_request_subset_but_not_more_rights_than_offer(self):
        offer=self.offer()
        with self.assertRaises(PairingDenied):self.request(offer,scopes=frozenset({DeviceScope.AUDIO}))
        pending=self.request(offer,scopes=frozenset({DeviceScope.RESULTS}))
        credential=self.registry.approve(pending,user_confirmed=True)
        self.access(credential,DeviceScope.RESULTS)
        with self.assertRaises(PairingDenied):self.access(credential)

    def test_credential_fields_do_not_expand_server_side_scope(self):
        credential=self.credential();forged=replace(credential,scopes=frozenset(DeviceScope))
        with self.assertRaises(PairingDenied):self.access(forged,DeviceScope.AUDIO)

    def test_wrong_secret_device_token_id_or_fingerprint_is_denied(self):
        credential=self.credential()
        for action in (lambda:self.access(credential,token='z'*43),lambda:self.access(credential,device='other-device'),
                       lambda:self.access(credential,fingerprint='b'*64),
                       lambda:self.access(replace(credential,token_id='0'*32))):
            with self.assertRaises(PairingDenied):action()
        self.access(credential)

    def test_wrong_offer_secret_or_fingerprint_does_not_create_pending(self):
        offer=self.offer()
        for challenge,fingerprint in [('z'*43,self.fingerprint),(offer.challenge,'b'*64)]:
            with self.assertRaises(PairingDenied):self.registry.request_pairing(offer.offer_id,challenge,'device',self.scopes,fingerprint)
        self.assertIsNone(self.registry._pending);self.assertIsNone(self.registry._grant)

    def test_failed_claim_budget_closes_window(self):
        offer=self.offer()
        for _ in range(8):
            with self.assertRaises(PairingDenied):self.registry.request_pairing(offer.offer_id,'z'*43,'device',self.scopes,self.fingerprint)
        with self.assertRaises(PairingDenied):self.request(offer)
        self.assertIsNone(self.registry._window)

    def test_unknown_offer_id_cannot_consume_legitimate_attempt_budget(self):
        offer=self.offer()
        for _ in range(10):
            with self.assertRaises(PairingDenied):self.registry.request_pairing('0'*32,offer.challenge,'device',self.scopes,self.fingerprint)
        self.assertEqual(self.registry._attempts,0);self.request(offer)

    def test_window_expiry_boundary_is_closed(self):
        offer=self.offer(ttl=10);self.clock[0]=110
        with self.assertRaises(PairingDenied):self.request(offer)

    def test_pending_expiry_blocks_late_local_approval(self):
        pending=self.request(self.offer(ttl=10));self.clock[0]=110
        with self.assertRaises(PairingDenied):self.registry.approve(pending,user_confirmed=True)
        self.assertIsNone(self.registry._pending)

    def test_token_expiry_boundary_and_no_automatic_refresh(self):
        credential=self.credential(token_ttl=10);self.clock[0]=109.999;self.access(credential)
        self.clock[0]=110
        with self.assertRaises(PairingDenied):self.access(credential)
        self.assertIsNone(self.registry._grant)

    def test_token_can_be_rechecked_before_expiry_but_decision_is_not_a_permit(self):
        credential=self.credential();one=self.access(credential);two=self.access(credential)
        self.assertEqual(one,two);self.assertFalse(hasattr(one,'token'))
        self.registry.revoke_device(credential.device_id,user_confirmed=True)
        with self.assertRaises(PairingDenied):self.access(credential)

    def test_lan_off_revokes_existing_token_and_does_not_revive_on_reenable(self):
        credential=self.credential();self.registry.set_lan_permission(False,user_confirmed=True)
        self.assertFalse(self.registry.lan_permission)
        self.registry.set_lan_permission(True,user_confirmed=True)
        with self.assertRaises(PairingDenied):self.access(credential)

    def test_lan_off_cancels_pending_request_and_open_window(self):
        pending=self.request();self.registry.set_lan_permission(False,user_confirmed=True)
        self.registry.set_lan_permission(True,user_confirmed=True)
        with self.assertRaises(PairingDenied):self.registry.approve(pending,user_confirmed=True)
        offer=self.offer();self.registry.set_lan_permission(False,user_confirmed=True)
        self.registry.set_lan_permission(True,user_confirmed=True)
        with self.assertRaises(PairingDenied):self.request(offer)

    def test_repeated_permission_on_does_not_silently_revoke_current_grant(self):
        credential=self.credential();self.registry.set_lan_permission(True,user_confirmed=True);self.access(credential)

    def test_only_one_live_device_and_no_silent_replacement(self):
        credential=self.credential()
        with self.assertRaises(PairingDenied):self.offer()
        self.access(credential);self.registry.revoke_device(credential.device_id,user_confirmed=True)
        replacement=self.credential()
        with self.assertRaises(PairingDenied):self.access(credential)
        self.access(replacement)

    def test_cancel_pairing_does_not_revoke_previously_approved_device(self):
        credential=self.credential();self.registry.cancel_pairing(user_confirmed=True);self.access(credential)

    def test_cancel_pending_and_device_revoke_require_local_actions(self):
        pending=self.request()
        with self.assertRaises(PairingDenied):self.registry.cancel_pairing()
        with self.assertRaises(PairingDenied):self.registry.revoke_device(pending.device_id)
        self.registry.cancel_pairing(user_confirmed=True)
        with self.assertRaises(PairingDenied):self.registry.approve(pending,user_confirmed=True)

    def test_revoke_pending_device_prevents_later_approval(self):
        pending=self.request();self.registry.revoke_device(pending.device_id,user_confirmed=True)
        with self.assertRaises(PairingDenied):self.registry.approve(pending,user_confirmed=True)

    def test_expired_device_can_be_replaced_only_by_new_registration(self):
        old=self.credential(token_ttl=10);self.clock[0]=110;replacement=self.credential()
        with self.assertRaises(PairingDenied):self.access(old)
        self.access(replacement)

    def test_ttl_types_and_scope_bounds_are_strict(self):
        for ttl in (True,0,121,1.5):
            with self.assertRaises(PairingDenied):self.offer(ttl=ttl)
        pending=self.request()
        for ttl in (True,0,3601,1.5):
            with self.assertRaises(PairingDenied):self.registry.approve(pending,token_ttl=ttl,user_confirmed=True)
        self.registry.approve(pending,user_confirmed=True)

    def test_invalid_large_or_untyped_inputs_are_rejected_before_secret_hash(self):
        offer=self.offer()
        for challenge,scopes in [('x'*100000,self.scopes),(offer.challenge,{'control'}),(offer.challenge,frozenset())]:
            with self.assertRaises(PairingDenied):self.registry.request_pairing(offer.offer_id,challenge,'device',scopes,self.fingerprint)

    def test_no_raw_secret_is_retained_in_window_or_grant_and_repr_is_redacted(self):
        offer=self.offer();window=self.registry._window
        self.assertFalse(hasattr(window,'challenge'));self.assertNotIn(offer.challenge,repr(offer));self.assertNotIn(offer.challenge,repr(window))
        credential=self.registry.approve(self.request(offer),user_confirmed=True)
        self.assertFalse(hasattr(self.registry._grant,'token'));self.assertNotIn(credential.token,repr(credential))
        self.assertNotIn(credential.device_id,repr(credential));self.assertNotIn(credential.token,repr(self.registry._grant))

    def test_rng_failure_during_offer_is_sanitized_and_leaves_no_window(self):
        self.registry.set_lan_permission(True,user_confirmed=True)
        with patch('backend.livecue.security.pairing.secrets.token_urlsafe',side_effect=OSError('synthetic secret')):
            with self.assertRaises(PairingDenied) as caught:self.registry.open_window(self.fingerprint,self.scopes,user_confirmed=True)
        self.assertNotIn('secret',str(caught.exception));self.assertIsNone(self.registry._window)

    def test_rng_failure_during_approval_consumes_request_without_partial_grant(self):
        pending=self.request()
        with patch('backend.livecue.security.pairing.secrets.token_urlsafe',side_effect=OSError('synthetic secret')):
            with self.assertRaises(PairingDenied):self.registry.approve(pending,user_confirmed=True)
        self.assertIsNone(self.registry._grant)
        with self.assertRaises(PairingDenied):self.registry.approve(pending,user_confirmed=True)

    def test_clock_rollback_revokes_all_and_stays_failed(self):
        credential=self.credential();self.clock[0]=99
        with self.assertRaises(PairingDenied):self.access(credential)
        self.assertFalse(self.registry.lan_permission);self.clock[0]=101
        with self.assertRaises(PairingDenied):self.registry.set_lan_permission(True,user_confirmed=True)
        self.registry.set_lan_permission(False,user_confirmed=True)

    def test_invalid_clock_is_fail_closed(self):
        for invalid in (True,float('nan'),float('inf'),-1):
            registry=PairingRegistry(clock=lambda:invalid);self.addCleanup(registry.close)
            with self.assertRaises(PairingDenied):registry.set_lan_permission(True,user_confirmed=True)
            self.assertFalse(registry.lan_permission)

    def test_close_and_fresh_registry_never_restore_previous_rights(self):
        credential=self.credential();self.registry.close();self.registry.close()
        with self.assertRaises(PairingDenied):self.access(credential)
        other=PairingRegistry(clock=lambda:100.0);self.addCleanup(other.close);other.set_lan_permission(True,user_confirmed=True)
        with self.assertRaises(PairingDenied):other.check_access(credential.token_id,credential.token,credential.device_id,DeviceScope.CONTROL,self.fingerprint)

    def test_concurrent_registration_challenge_is_consumed_exactly_once(self):
        offer=self.offer();accepted=[];denied=[]
        def claim():
            try:accepted.append(self.request(offer))
            except PairingDenied:denied.append(True)
        threads=[Thread(target=claim) for _ in range(12)]
        for thread in threads:thread.start()
        for thread in threads:thread.join(2);self.assertFalse(thread.is_alive())
        self.assertEqual((len(accepted),len(denied)),(1,11))

    def test_concurrent_approval_issues_only_one_credential(self):
        pending=self.request();accepted=[];denied=[]
        def approve():
            try:accepted.append(self.registry.approve(pending,user_confirmed=True))
            except PairingDenied:denied.append(True)
        threads=[Thread(target=approve) for _ in range(6)]
        for thread in threads:thread.start()
        for thread in threads:thread.join(2);self.assertFalse(thread.is_alive())
        self.assertEqual((len(accepted),len(denied)),(1,5));self.access(accepted[0])

    def test_access_check_and_revocation_serialize_but_decision_is_not_durable(self):
        import backend.livecue.security.pairing as pairing
        credential=self.credential();entered=Event();release=Event();attempted=Event();done=Event();decisions=[];errors=[];digest=pairing._digest
        def blocked(value):
            entered.set()
            if not release.wait(2):raise RuntimeError('synthetic timeout')
            return digest(value)
        def check():
            try:decisions.append(self.access(credential))
            except Exception:errors.append(True)
        def revoke():
            attempted.set();self.registry.revoke_device(credential.device_id,user_confirmed=True);done.set()
        with patch.object(pairing,'_digest',side_effect=blocked):
            checker=Thread(target=check);checker.start();self.assertTrue(entered.wait(2));revoker=Thread(target=revoke);revoker.start()
            try:self.assertTrue(attempted.wait(2));self.assertFalse(done.wait(.03))
            finally:release.set();checker.join(2);revoker.join(2)
        self.assertEqual(errors,[]);self.assertEqual(len(decisions),1);self.assertTrue(done.is_set())
        with self.assertRaises(PairingDenied):self.access(credential)


if __name__=='__main__':unittest.main()
