import copy
from dataclasses import FrozenInstanceError, replace
import json
from pathlib import Path
import sys
from threading import Barrier, Event, Thread
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))

from backend.livecue.application.engine_session import EngineSession, SimulationRegistry
from backend.livecue.domain.engines import EngineSettings, LLMEngine, LLMSettings, STTEngine, STTSettings
from backend.livecue.providers.contracts import AudioSegment, LLMReply, STTCapabilities
from backend.livecue.providers.fakes import FakeLLMProvider, FakeSTTProvider
from backend.livecue.security.policy import PolicyGate
from policy_synthetic_support import install_synthetic_permission
from check_engine_contracts import cloud_llm, cloud_stt, exercise_matrix
from llm_contract import State, request_from_dict, run


class EngineContractTests(unittest.TestCase):
    def setUp(self):
        self.network = []

        def deny(*args, **kwargs):
            self.network.append('attempt')
            raise AssertionError('Network is forbidden')

        for target in ['socket.create_connection', 'socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo']:
            p = patch(target, side_effect=deny)
            p.start()
            self.addCleanup(p.stop)
        self.local_stt = FakeSTTProvider(STTEngine.OPENVINO_WHISPER)
        self.cloud_stt = FakeSTTProvider(STTEngine.GEMINI_LIVE)
        self.local_llm = FakeLLMProvider(LLMEngine.LLAMA_CPP_GEMMA)
        self.cloud_llm = FakeLLMProvider(LLMEngine.GEMINI)
        self.registry = SimulationRegistry((self.local_stt, self.cloud_stt), (self.local_llm, self.cloud_llm))
        self.gate = PolicyGate()
        self.session = EngineSession('synthetic-session', self.registry, policy=self.gate)
        self.addCleanup(self.session.stop)

    def tearDown(self):
        self.assertEqual(self.network, [])

    def audio(self, segment_id='segment-1'):
        return AudioSegment(segment_id, 0, bytes(3200))

    def generate(self, request_id='request-1', session=None, authorization=None):
        session = session or self.session
        return session.generate(request_id, '{"synthetic":true}', snapshot=session.snapshot(), authorization=authorization)

    def test_four_routes_are_simulated_and_grounding_checked(self):
        report = exercise_matrix()
        self.assertEqual(report['status'], 'OFFLINE_MATRIX_PASS')
        self.assertEqual(len(report['combinations']), 4)
        self.assertEqual(report['network_attempts'], 0)

    def test_defaults_roundtrip_immutable_without_secrets(self):
        config = EngineSettings()
        self.assertEqual((config.stt.provider, config.llm.provider), (STTEngine.OPENVINO_WHISPER, LLMEngine.LLAMA_CPP_GEMMA))
        self.assertEqual(EngineSettings.from_dict(json.loads(json.dumps(config.to_dict()))), config)
        with self.assertRaises(FrozenInstanceError):
            config.stt.device = 'CPU'
        self.assertEqual(self.generate().code, 'not_running')
        self.assertEqual(self.local_llm.calls, 0)

    def test_invalid_settings_and_secret_fields_fail_closed(self):
        for edit in ['api_key', 'url', 'token']:
            value = EngineSettings().to_dict()
            value['stt'][edit] = 'synthetic-sentinel'
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                EngineSettings.from_dict(value)
        for change in [{'schema_version': True}, {'schema_version': 2}, {'stt': []}]:
            with self.assertRaises(ValueError):
                EngineSettings.from_dict({**EngineSettings().to_dict(), **change})
        for construct in [lambda: STTSettings(provider=LLMEngine.GEMINI), lambda: cloud_llm().__class__(device='GPU.0'),
                          lambda: STTSettings(device=[]), lambda: LLMSettings(model='https://invalid')]:
            with self.assertRaises(ValueError):
                construct()

    def test_stt_setting_change_preserves_llm_and_requires_resume(self):
        old = self.session.resume()
        new = self.session.update_stt(cloud_stt(), expected_revision=old.config_revision)
        self.assertIs(old.settings.llm, new.settings.llm)
        self.assertEqual(new.config_revision, old.config_revision + 1)
        self.assertTrue(new.paused)
        self.assertFalse(self.session.is_current(self.generate().identity))
        self.assertEqual(self.local_stt.calls + self.cloud_stt.calls, 0)

    def test_llm_setting_change_preserves_stt_and_old_snapshot_cannot_dispatch(self):
        old = self.session.resume()
        new = self.session.update_llm(cloud_llm(), expected_revision=old.config_revision)
        self.assertIs(old.settings.stt, new.settings.stt)
        self.session.resume()
        result = self.session.generate('old', '{}', snapshot=old)
        self.assertEqual(result.code, 'stale_snapshot')
        self.assertEqual(self.cloud_llm.calls + self.local_llm.calls, 0)

    def test_noop_and_stale_concurrent_update(self):
        old = self.session.resume()
        self.assertEqual(self.session.update_stt(old.settings.stt, expected_revision=1), old)
        self.session.update_stt(cloud_stt(), expected_revision=1)
        with self.assertRaises(ValueError):
            self.session.update_llm(cloud_llm(), expected_revision=1)
        self.assertEqual(self.session.snapshot().settings.llm, old.settings.llm)

    def test_concurrent_settings_updates_require_fresh_revision(self):
        self.session.resume()
        barrier = Barrier(3)
        outcomes = []
        def change(call):
            barrier.wait(timeout=1)
            try:
                call(expected_revision=1)
                outcomes.append('updated')
            except ValueError:
                outcomes.append('stale')
        threads = [Thread(target=change, args=(lambda **kw: self.session.update_stt(cloud_stt(), **kw),)),
                   Thread(target=change, args=(lambda **kw: self.session.update_llm(cloud_llm(), **kw),))]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=1)
        for thread in threads:
            thread.join(1)
            self.assertFalse(thread.is_alive())
        self.assertCountEqual(outcomes, ['updated', 'stale'])
        state = self.session.snapshot()
        self.assertEqual(state.config_revision, 2)
        self.assertTrue(state.paused)
        self.assertNotEqual(state.settings.stt == cloud_stt(), state.settings.llm == cloud_llm())

    def test_missing_provider_does_not_call_alternative(self):
        session = EngineSession('missing', SimulationRegistry(llm=(self.cloud_llm,)))
        session.resume()
        self.assertEqual(self.generate(session=session).code, 'provider_unavailable')
        self.assertEqual(self.cloud_llm.calls, 0)
        session.stop()

    def test_failure_does_not_retry_fallback_or_echo_exception(self):
        def fail(token):
            raise RuntimeError('synthetic-private-sentinel')
        self.local_llm.before_return = fail
        self.session.resume()
        result = self.generate()
        self.assertEqual((result.status, result.code), ('error', 'provider_failed'))
        self.assertNotIn('sentinel', repr(result))
        self.assertEqual((self.local_llm.calls, self.cloud_llm.calls), (1, 0))
        self.assertEqual(self.generate().code, 'duplicate')
        self.assertEqual(self.local_llm.calls, 1)

    def test_live_or_duplicate_providers_rejected_before_invocation(self):
        self.cloud_llm.simulated = False
        with self.assertRaises(ValueError):
            SimulationRegistry(llm=(self.cloud_llm,))
        with self.assertRaises(ValueError):
            SimulationRegistry(stt=(self.local_stt, self.local_stt))
        self.session.update_llm(cloud_llm(), expected_revision=1)
        self.session.resume()
        self.assertEqual(self.generate().code, 'live_provider_disabled')
        self.assertEqual(self.cloud_llm.calls, 0)

    def test_audio_bounds_and_sensitive_repr(self):
        for pcm in [b'', b'\0', bytes(384002), bytearray(4)]:
            with self.assertRaises(ValueError):
                AudioSegment('segment', 0, pcm)
        with self.assertRaises(ValueError):
            AudioSegment('segment', True, bytes(4))
        self.assertNotIn('pcm16', repr(self.audio()))

    def test_partial_final_order_and_absent_metadata_preserved(self):
        self.session.update_stt(cloud_stt(), expected_revision=1)
        state = self.session.resume()
        auth = install_synthetic_permission(self.gate, state, 'stt', 'partial-case')
        result = self.session.transcribe('stt-1', self.audio(), snapshot=state, authorization=auth)
        self.assertEqual(result.status, 'completed')
        self.assertEqual([x.is_final for x in result.output.events], [False, True])
        self.assertEqual([x.revision for x in result.output.events], [1, 2])
        self.assertTrue(all(x.confidence is None and x.start_sample is None for x in result.output.events))
        self.assertEqual(result.output.info.actual_device, 'simulated')

    def test_bad_transcript_order_or_invented_metadata_rejected(self):
        transforms = [lambda r: replace(r, events=r.events * 2),
                      lambda r: replace(r, events=(replace(r.events[0], confidence=.9),)),
                      lambda r: replace(r, events=(replace(r.events[0], start_sample=0, end_sample=100),)),
                      lambda r: replace(r, events=(replace(r.events[0], is_final=False),)),
                      lambda r: replace(r, events=(replace(r.events[0], segment_id='other'),))]
        original = self.local_stt.transcribe
        for index, transform in enumerate(transforms):
            self.local_stt.transcribe = lambda *args, transform=transform: transform(original(*args))
            state = self.session.resume()
            result = self.session.transcribe(f'bad-{index}', self.audio(f'seg-{index}'), snapshot=state)
            self.assertEqual(result.code, 'invalid_provider_reply')

    def test_supported_metadata_must_be_finite_and_within_audio(self):
        self.local_stt.capabilities = STTCapabilities(timestamps=True, confidence=True)
        original = self.local_stt.transcribe
        state = self.session.resume()
        variants = [({}, 'completed'), ({'end_sample': 1601}, 'rejected'),
                    ({'confidence': float('nan')}, 'rejected'), ({'confidence': True}, 'rejected'),
                    ({'start_sample': -1}, 'rejected')]
        for index, (changes, expected) in enumerate(variants):
            def changed(*args, changes=changes):
                reply = original(*args)
                event = replace(reply.events[0], start_sample=0, end_sample=1600, confidence=.5)
                return replace(reply, events=(replace(event, **changes),))
            self.local_stt.transcribe = changed
            result = self.session.transcribe(f'metadata-{index}', self.audio(f'seg-{index}'), snapshot=state)
            self.assertEqual(result.status, expected)

    def test_bad_device_identity_or_oversized_generation_rejected(self):
        original = self.local_llm.generate
        state = self.session.resume()
        for index, transform in enumerate([lambda r: replace(r, info=replace(r.info, actual_device='GPU.0')),
                                            lambda r: replace(r, info=replace(r.info, model='other')),
                                            lambda r: replace(r, raw_json='x' * 16385)]):
            self.local_llm.generate = lambda *args, transform=transform: transform(original(*args))
            self.assertEqual(self.session.generate(f'bad-{index}', '{}', snapshot=state).code, 'invalid_provider_reply')

    def blocked_call(self, kind='llm'):
        entered, release = Event(), Event()
        def wait(token):
            entered.set()
            if not release.wait(2):
                raise AssertionError('Test release timeout')
        provider = self.local_llm if kind == 'llm' else self.local_stt
        provider.before_return = wait
        state = self.session.resume()
        results = []
        invoke = (lambda: self.session.generate('inflight', '{}', snapshot=state)) if kind == 'llm' else (
            lambda: self.session.transcribe('inflight', self.audio(), snapshot=state))
        thread = Thread(target=lambda: results.append(invoke()))
        thread.start()
        self.addCleanup(lambda: (release.set(), thread.join(3)))
        self.assertTrue(entered.wait(1))
        return release, thread, results

    def test_stt_and_llm_can_overlap_but_each_kind_is_bounded(self):
        release, thread, results = self.blocked_call()
        self.assertEqual(self.generate('second').code, 'busy')
        transcription = self.session.transcribe('parallel', self.audio(), snapshot=self.session.snapshot())
        self.assertEqual(transcription.status, 'completed')
        release.set(); thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results[0].status, 'completed')

    def test_setting_change_during_call_discards_result_and_keeps_slot_until_return(self):
        release, thread, results = self.blocked_call()
        self.session.update_llm(cloud_llm(), expected_revision=1)
        self.session.resume()
        self.assertEqual(self.generate('new').code, 'busy')
        release.set(); thread.join(1)
        self.assertEqual(results[0].status, 'discarded')
        self.assertIsNone(results[0].output)
        auth = install_synthetic_permission(self.gate, self.session.snapshot(), 'llm', 'changed-case')
        self.assertEqual(self.generate('new', authorization=auth).status, 'completed')

    def test_stt_setting_change_discards_inflight_stt(self):
        release, thread, results = self.blocked_call('stt')
        self.session.update_stt(cloud_stt(), expected_revision=1)
        release.set(); thread.join(1)
        self.assertEqual(results[0].status, 'discarded')
        self.assertEqual(self.cloud_stt.calls, 0)

    def test_context_change_discards_inflight_and_stale_snapshot(self):
        old = self.session.resume()
        release, thread, results = self.blocked_call()
        self.session.update_context(expected_revision=1)
        self.session.resume()
        release.set(); thread.join(1)
        self.assertEqual(results[0].status, 'discarded')
        self.assertEqual(self.session.generate('old-context', '{}', snapshot=old).code, 'stale_snapshot')
        with self.assertRaises(ValueError):
            self.session.update_context(expected_revision=1)

    def test_cancel_inflight_blocks_output_and_duplicate_retry(self):
        release, thread, results = self.blocked_call()
        self.assertFalse(self.session.cancel('llm', 'other'))
        self.assertTrue(self.session.cancel('llm', 'inflight'))
        release.set(); thread.join(1)
        self.assertEqual(results[0].status, 'discarded')
        self.assertEqual(self.generate('inflight').code, 'duplicate')

    def test_stop_during_call_cannot_restart_or_submit(self):
        release, thread, results = self.blocked_call()
        self.session.stop()
        self.assertEqual(self.generate('after-stop').code, 'not_running')
        release.set(); thread.join(1)
        self.assertEqual(results[0].status, 'discarded')
        with self.assertRaises(ValueError):
            self.session.resume()

    def test_pause_resume_epoch_prevents_reusing_delivered_results(self):
        self.session.resume()
        result = self.generate()
        self.assertTrue(self.session.is_current(result.identity))
        self.session.pause()
        self.session.resume()
        self.assertFalse(self.session.is_current(result.identity))
        self.assertEqual(self.generate('fresh').status, 'completed')

    def test_expired_work_is_discarded_without_wall_clock_sleep(self):
        now = [0.]
        self.local_llm.before_return = lambda token: now.__setitem__(0, 181.)
        session = EngineSession('deadline', self.registry, clock=lambda: now[0])
        session.resume()
        self.assertEqual(self.generate(session=session).status, 'discarded')
        session.stop()

    def test_request_memory_is_bounded_and_duplicate_segment_id_rejected(self):
        state = self.session.resume()
        self.assertEqual(self.session.transcribe('stt-1', self.audio(), snapshot=state).status, 'completed')
        self.assertEqual(self.session.transcribe('stt-2', self.audio(), snapshot=state).code, 'duplicate')
        with patch.object(EngineSession, 'MAX_REQUESTS', 2):
            self.assertEqual(self.generate('one').status, 'completed')
            self.assertEqual(self.generate('two').code, 'session_request_limit')

    def test_invalid_input_does_not_invoke_provider(self):
        state = self.session.resume()
        for payload in ['', 'x' * 65537, '\ud800', {}]:
            self.assertEqual(self.session.generate('invalid', payload, snapshot=state).code, 'invalid_input')
        self.assertEqual(self.session.generate('bad/id', '{}', snapshot=state).code, 'invalid_input')
        self.assertEqual(self.local_llm.calls, 0)

    def test_transport_completion_still_requires_domain_grounding(self):
        case = copy.deepcopy(json.loads((ROOT / 'tests/fixtures/synthetic/llm-contract-v2-cases.json').read_text(encoding='utf-8'))['cases'][0])
        session = EngineSession(case['request']['session_id'], self.registry)
        state = session.resume()
        for value in [case['request'], case['response']]:
            value['config_revision'] = state.config_revision
            value['context_revision'] = state.context_revision
        case['response']['transcript_evidence'][0]['quote'] = '원문에 없는 합성 문장'
        self.local_llm.raw_json = json.dumps(case['response'], ensure_ascii=False)
        request = request_from_dict(case['request'])
        envelopes = []
        def provider(payload):
            result = session.generate(request.request_id, payload, snapshot=state)
            envelopes.append(result)
            return result.output.raw_json
        result = run(request, provider, lambda: State(state.session_id, state.config_revision, state.context_revision))
        self.assertEqual(envelopes[0].status, 'completed')
        self.assertTrue(envelopes[0].output.requires_grounding_validation)
        self.assertEqual(result.status, 'rejected')
        self.assertIsNone(result.card)
        session.stop()


if __name__ == '__main__':
    unittest.main()
