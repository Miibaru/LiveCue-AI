from dataclasses import FrozenInstanceError, replace
from pathlib import Path
import sys
from threading import Barrier, Event, Thread
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))

from backend.livecue.application.engine_session import EngineSession, SimulationRegistry
from backend.livecue.domain.engines import EngineSettings, LLMEngine, STTEngine
from backend.livecue.providers.contracts import AudioSegment, Cancellation, Identity
from backend.livecue.providers.fakes import FakeLLMProvider, FakeSTTProvider
from backend.livecue.security.policy import (ALL_TEXT, BillingEvidence, BillingState, CallIntent, Consent,
    CostPermission, DataKind, Permit, PolicyDenied, PolicyGate, Purpose, Scope)
from check_engine_contracts import cloud_llm, cloud_stt
from check_policy_gate import exercise_cases
from policy_synthetic_support import synthetic_records


class PolicyGateTests(unittest.TestCase):
    def setUp(self):
        self.attempts = []
        def deny(*args, **kwargs):
            self.attempts.append('network')
            raise AssertionError('No network allowed')
        for target in ['socket.create_connection', 'socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo']:
            p = patch(target, side_effect=deny)
            p.start(); self.addCleanup(p.stop)
        self.now = [1000.]
        self.scope = Scope(Purpose.LLM, 'gemini', 'synthetic-project', 'unconfigured', 'unconfigured', 'synthetic-session', 1)

    def tearDown(self):
        self.assertEqual(self.attempts, [])

    def fixture(self, *, paid=True, limit=16, max_calls=16):
        gate = PolicyGate(clock=lambda: self.now[0])
        auth, records = synthetic_records(self.scope, paid=paid, now=1000, limit=limit, max_calls=max_calls)
        for record in records:
            gate.install(record)
        return gate, auth, records

    def intent(self, auth, request_id='request-1'):
        return CallIntent(self.scope, Identity(self.scope.session_id, 1, 1, 1, request_id), ALL_TEXT, auth)

    def token(self):
        return Cancellation(time.monotonic() + 30, time.monotonic)

    def test_synthetic_denial_cases_have_zero_unauthorized_admissions(self):
        result = exercise_cases()
        self.assertEqual(result['status'], 'OFFLINE_POLICY_CASES_PASS')
        self.assertEqual(result['unauthorized_fake_admissions'], 0)
        self.assertEqual(result['authorized_fake_admissions'], 2)
        self.assertEqual(result['network_attempts'], 0)

    def test_bad_metadata_and_understated_categories_rejected(self):
        gate, auth, _ = self.fixture()
        for changes in [{'estimated_units': True}, {'estimated_units': -1}, {'currency': []}]:
            with self.assertRaises(ValueError):
                replace(auth, **changes)
        for changes in [{'data_kinds': frozenset({DataKind.TEXT})},
                        {'identity': Identity('synthetic-session', True, 1, 1, 'r')},
                        {'identity': Identity('other-session', 1, 1, 1, 'r')}]:
            with self.assertRaises(ValueError):
                replace(self.intent(auth), **changes)
        with self.assertRaises(PolicyDenied):
            gate.reserve({}, self.token())

    def test_permit_forgery_and_replay_cannot_call_twice(self):
        gate, auth, _ = self.fixture()
        permit = gate.reserve(self.intent(auth), self.token())
        calls = []
        with self.assertRaises(FrozenInstanceError):
            permit.nonce = 'modified'
        with self.assertRaises(PolicyDenied):
            gate.begin(Permit(permit.nonce), lambda: calls.append(1))
        other, _, _ = self.fixture()
        with self.assertRaises(PolicyDenied):
            other.begin(permit, lambda: calls.append(1))
        gate.begin(permit, lambda: calls.append(1))
        self.assertTrue(gate.finish(permit))
        self.assertFalse(gate.finish(permit))
        with self.assertRaises(PolicyDenied):
            gate.begin(permit, lambda: calls.append(1))
        self.assertEqual(calls, [1])
        self.assertFalse(gate.abort(permit))
        self.assertEqual(gate.usage(auth.cost_id).held_units, 0)

    def test_records_cannot_be_replaced_to_reset_budget(self):
        gate, auth, records = self.fixture()
        gate.revoke(CostPermission, auth.cost_id)
        with self.assertRaises(ValueError):
            gate.install(replace(records[1], limit_units=100))
        with self.assertRaises(PolicyDenied):
            gate.reserve(self.intent(auth), self.token())

    def test_revocation_between_reservation_and_begin_releases_budget(self):
        for record_type, index in [(Consent, 0), (CostPermission, 1), (BillingEvidence, 2)]:
            gate, auth, records = self.fixture()
            permit = gate.reserve(self.intent(auth), self.token())
            gate.revoke(record_type, records[index].record_id)
            calls = []
            with self.assertRaises(PolicyDenied):
                gate.begin(permit, lambda: calls.append(1))
            usage = gate.usage(auth.cost_id)
            self.assertEqual((usage.committed_units, usage.held_units, usage.held_calls), (0, 0, 0))
            self.assertEqual(calls, [])

    def test_expiration_after_reservation_blocks_admission(self):
        gate, auth, _ = self.fixture()
        permit = gate.reserve(self.intent(auth), self.token())
        self.now[0] = 1600.
        with self.assertRaises(PolicyDenied):
            gate.begin(permit, lambda: self.fail('Expired request admitted'))
        self.assertEqual(gate.usage(auth.cost_id).held_units, 0)

    def test_abort_before_begin_refunds_hold_but_not_request_identity(self):
        gate, auth, _ = self.fixture()
        permit = gate.reserve(self.intent(auth), self.token())
        self.assertTrue(gate.abort(permit))
        self.assertFalse(gate.abort(permit))
        self.assertEqual(gate.usage(auth.cost_id).held_units, 0)
        with self.assertRaises(PolicyDenied):
            gate.reserve(self.intent(auth), self.token())

    def test_rollback_and_nonfinite_clock_block_new_requests(self):
        for value in [999., float('nan'), float('inf')]:
            gate, auth, _ = self.fixture()
            permit = gate.reserve(self.intent(auth), self.token())
            gate.abort(permit)
            self.now[0] = value
            with self.assertRaises(PolicyDenied):
                gate.reserve(self.intent(auth, 'new'), self.token())
            self.now[0] = 1000.

    def test_concurrent_reservations_cannot_overspend_or_exceed_free_quota(self):
        for paid in [True, False]:
            gate, auth, _ = self.fixture(paid=paid, limit=6, max_calls=16 if paid else 1)
            barrier = Barrier(3); results = []
            def request(request_id):
                barrier.wait(timeout=1)
                try:
                    results.append(gate.reserve(self.intent(auth, request_id), self.token()))
                except PolicyDenied as exc:
                    results.append(exc.code)
            threads = [Thread(target=request, args=(name,)) for name in ['one', 'two']]
            for thread in threads:thread.start()
            barrier.wait(timeout=1)
            for thread in threads:
                thread.join(1); self.assertFalse(thread.is_alive())
            permits = [x for x in results if type(x) is Permit]
            self.assertEqual(len(permits), 1)
            self.assertIn('budget_exceeded' if paid else 'call_limit_exceeded', results)
            self.assertEqual(gate.usage(auth.cost_id).held_calls, 1)
            calls = []
            gate.begin(permits[0], lambda: calls.append(1))
            gate.finish(permits[0])
            with self.assertRaises(PolicyDenied):gate.reserve(self.intent(auth, 'three'), self.token())
            self.assertEqual(calls, [1])

    def test_free_quota_does_not_overflow_or_upgrade_to_paid(self):
        gate, auth, _ = self.fixture(paid=False, max_calls=1)
        first = gate.reserve(self.intent(auth), self.token())
        with self.assertRaises(PolicyDenied):gate.reserve(self.intent(auth, 'two'), self.token())
        gate.begin(first, lambda: None); gate.finish(first)
        with self.assertRaises(PolicyDenied):gate.reserve(self.intent(auth, 'three'), self.token())
        self.assertEqual(gate.usage(auth.cost_id).committed_calls, 1)

    def test_failed_or_cancelled_admitted_work_keeps_full_bound(self):
        for error in [False, True]:
            gate, auth, _ = self.fixture(limit=4)
            token = self.token(); permit = gate.reserve(self.intent(auth), token)
            def start():
                if error:raise RuntimeError('synthetic-failure')
            if error:
                with self.assertRaises(RuntimeError):gate.begin(permit, start)
            else:
                gate.begin(permit, start); token.cancel(); self.assertFalse(gate.finish(permit))
            usage = gate.usage(auth.cost_id)
            self.assertEqual((usage.committed_units, usage.held_units, usage.committed_calls), (4, 0, 1))
            with self.assertRaises(PolicyDenied):gate.reserve(self.intent(auth, 'retry'), self.token())

    def test_gate_capacity_stays_bounded(self):
        gate, auth, _ = self.fixture()
        with patch.object(PolicyGate, 'MAX_REQUESTS', 1):
            permit = gate.reserve(self.intent(auth), self.token()); gate.abort(permit)
            with self.assertRaises(PolicyDenied):gate.reserve(self.intent(auth, 'next'), self.token())
        with patch.object(PolicyGate, 'MAX_RECORDS', 3):
            _, records = synthetic_records(self.scope, 'new', now=1000)
            with self.assertRaises(ValueError):gate.install(records[0])

    def session_fixture(self, *, both=False, policy=True, limit=16):
        gate, auth, records = self.fixture(limit=limit)
        llm = FakeLLMProvider(LLMEngine.GEMINI)
        stt = FakeSTTProvider(STTEngine.GEMINI_LIVE)
        settings = EngineSettings(cloud_stt(), cloud_llm()) if both else EngineSettings(llm=cloud_llm())
        session = EngineSession('synthetic-session', SimulationRegistry((stt,), (llm,)), settings,
                                policy=gate if policy else None)
        session.resume(); self.addCleanup(session.stop)
        return session, gate, auth, records, llm, stt

    def generate(self, session, auth=None, request_id='cloud-request'):
        return session.generate(request_id, '{"synthetic":true}', snapshot=session.snapshot(), authorization=auth)

    def test_default_deny_missing_gate_or_explicit_metadata(self):
        session, gate, auth, _, llm, _ = self.session_fixture(policy=False)
        self.assertEqual(self.generate(session, auth).status, 'denied')
        self.assertEqual(llm.calls, 0)
        session, gate, auth, _, llm, _ = self.session_fixture()
        self.assertEqual(self.generate(session).status, 'denied')
        self.assertEqual(llm.calls, 0)

    def test_provider_entry_allowed_only_with_both_records_and_evidence(self):
        session, gate, auth, _, llm, _ = self.session_fixture()
        self.assertEqual(self.generate(session, auth).status, 'completed')
        self.assertEqual(llm.calls, 1)
        self.assertEqual(gate.usage(auth.cost_id).committed_units, 4)

    def test_stale_config_or_changed_model_cannot_reuse_approval(self):
        session, gate, auth, _, llm, _ = self.session_fixture()
        session.update_llm(replace(cloud_llm(), model='other-model'), expected_revision=1)
        session.resume()
        result = self.generate(session, auth)
        self.assertEqual((result.status, result.code), ('denied', 'scope_mismatch'))
        self.assertEqual(llm.calls, 0)

    def test_expiry_during_response_discards_output_and_keeps_bound(self):
        session, gate, auth, _, llm, _ = self.session_fixture(limit=4)
        llm.before_return = lambda token: self.now.__setitem__(0, 1600.)
        result = self.generate(session, auth)
        self.assertEqual(result.status, 'discarded')
        self.assertIsNone(result.output)
        self.assertEqual(llm.calls, 1)
        self.assertEqual(gate.usage(auth.cost_id).committed_units, 4)

    def test_stop_after_reserve_before_admission_has_zero_provider_calls(self):
        session, gate, auth, _, llm, _ = self.session_fixture()
        entered, release = Event(), Event(); results = []
        original = gate.begin
        def delayed(permit, starter):
            entered.set()
            if not release.wait(2):raise AssertionError('Test release timeout')
            return original(permit, starter)
        with patch.object(gate, 'begin', side_effect=delayed):
            thread = Thread(target=lambda: results.append(self.generate(session, auth)))
            thread.start()
            self.addCleanup(lambda: (release.set(), thread.join(3)))
            self.assertTrue(entered.wait(1)); session.stop(); release.set(); thread.join(1)
            self.assertFalse(thread.is_alive())
        self.assertEqual(results[0].status, 'discarded')
        self.assertEqual(llm.calls, 0)
        self.assertEqual((gate.usage(auth.cost_id).committed_units, gate.usage(auth.cost_id).held_units), (0, 0))

    def test_revocation_does_not_wait_for_response_and_discards_inflight(self):
        session, gate, auth, _, llm, _ = self.session_fixture(limit=4)
        entered, release = Event(), Event(); results = []
        def block(token):
            entered.set()
            if not release.wait(2):raise AssertionError('Test release timeout')
        llm.before_return = block
        thread = Thread(target=lambda: results.append(self.generate(session, auth)))
        thread.start(); self.addCleanup(lambda: (release.set(), thread.join(3)))
        self.assertTrue(entered.wait(1))
        # This synchronous revocation would block until the test timeout if the
        # response consumption incorrectly held the gate's lock.
        self.assertTrue(gate.revoke(Consent, auth.consent_id))
        self.assertTrue(thread.is_alive())
        release.set(); thread.join(1); self.assertFalse(thread.is_alive())
        self.assertEqual(results[0].status, 'discarded')
        self.assertEqual(llm.calls, 1)
        self.assertEqual(gate.usage(auth.cost_id).committed_units, 4)
        self.assertEqual(self.generate(session, auth, 'retry').status, 'denied')
        self.assertEqual(llm.calls, 1)

    def test_stt_revocation_does_not_revoke_separate_llm_consent(self):
        session, gate, auth, _, llm, stt = self.session_fixture(both=True)
        stt_scope = replace(self.scope, purpose=Purpose.STT, provider='gemini_live')
        stt_auth, records = synthetic_records(stt_scope, 'stt', paid=True, now=1000)
        for record in records:gate.install(record)
        gate.revoke(Consent, stt_auth.consent_id)
        result = session.transcribe('stt-request', AudioSegment('seg', 0, bytes(3200)),
                                    snapshot=session.snapshot(), authorization=stt_auth)
        self.assertEqual(result.status, 'denied')
        self.assertEqual(stt.calls, 0)
        self.assertEqual(self.generate(session, auth).status, 'completed')
        self.assertEqual(llm.calls, 1)

    def test_provider_error_does_not_echo_payload_or_free_budget(self):
        session, gate, auth, _, llm, _ = self.session_fixture(limit=4)
        def fail(token):raise RuntimeError('synthetic-sensitive-sentinel')
        llm.before_return = fail
        result = self.generate(session, auth)
        self.assertEqual((result.status, result.code), ('error', 'provider_failed'))
        self.assertNotIn('sentinel', repr(result))
        self.assertEqual(gate.usage(auth.cost_id).committed_units, 4)
        self.assertEqual(self.generate(session, auth, 'retry').code, 'budget_exceeded')
        self.assertEqual(llm.calls, 1)


if __name__ == '__main__':
    unittest.main()
