"""4A offline routing probe; no live SDK/model or policy authorization."""

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.livecue.application.engine_session import EngineSession, SimulationRegistry
from backend.livecue.domain.engines import EngineSettings, LLMEngine, LLMSettings, STTEngine, STTSettings
from backend.livecue.providers.contracts import AudioSegment
from backend.livecue.providers.fakes import FakeLLMProvider, FakeSTTProvider
from backend.livecue.security.policy import PolicyGate
from policy_synthetic_support import install_synthetic_permission
from llm_contract import State, request_from_dict, run


def cloud_stt():
    return STTSettings(STTEngine.GEMINI_LIVE, 'unconfigured', 'unconfigured', 'cloud')


def cloud_llm():
    return LLMSettings(LLMEngine.GEMINI, 'unconfigured', 'unconfigured', 'cloud')


def exercise_matrix():
    attempts = []

    def deny(*args, **kwargs):
        attempts.append('blocked')
        raise AssertionError('Network forbidden in offline engine contract probe')

    fixture = json.loads((ROOT / 'tests/fixtures/synthetic/llm-contract-v2-cases.json').read_text(encoding='utf-8'))
    if not fixture['synthetic'] or fixture['contains_user_data']:
        raise ValueError('Only existing synthetic fixtures allowed')
    case = fixture['cases'][0]
    rows = []
    with ExitStack() as stack:
        for target in ['socket.create_connection', 'socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo']:
            stack.enter_context(patch(target, side_effect=deny))
        for index, (stt, llm) in enumerate([(s, l) for s in (STTSettings(), cloud_stt())
                                           for l in (LLMSettings(), cloud_llm())], 1):
            session_id, request_id = f'matrix-session-{index}', f'matrix-generation-{index}'
            identity = {'request_id': request_id, 'session_id': session_id, 'config_revision': 1, 'context_revision': 1}
            request = request_from_dict({**case['request'], **identity})
            raw = json.dumps({**case['response'], **identity}, ensure_ascii=False)
            stts = [FakeSTTProvider(engine) for engine in STTEngine]
            llms = [FakeLLMProvider(engine, raw_json=raw) for engine in LLMEngine]
            settings = EngineSettings(stt, llm)
            gate = PolicyGate()
            session = EngineSession(session_id, SimulationRegistry(stts, llms), settings, policy=gate)
            snapshot = session.resume()
            stt_auth = install_synthetic_permission(gate, snapshot, 'stt', 'matrix-stt') if stt.provider is STTEngine.GEMINI_LIVE else None
            llm_auth = install_synthetic_permission(gate, snapshot, 'llm', 'matrix-llm') if llm.provider is LLMEngine.GEMINI else None
            transcription = session.transcribe(f'matrix-transcription-{index}',
                                                AudioSegment('synthetic-segment', 0, bytes(3200)), snapshot=snapshot, authorization=stt_auth)

            def provider(payload):
                result = session.generate(request_id, payload, snapshot=snapshot, authorization=llm_auth)
                if result.status != 'completed':
                    raise RuntimeError('Synthetic generation not completed')
                return result.output.raw_json

            def current_state():
                state = session.snapshot()
                return State(state.session_id, state.config_revision, state.context_revision, state.closed or state.paused)

            outcome = run(request, provider, current_state)
            independent = session.snapshot().settings == settings
            session.stop()
            calls = {p.engine.value: p.calls for p in stts + llms}
            expected = {p.engine.value: int(p.engine in (stt.provider, llm.provider)) for p in stts + llms}
            ok = (transcription.status == 'completed' and transcription.output.events[-1].is_final
                  and transcription.output.info.actual_device == 'simulated' and outcome.status == 'draft'
                  and calls == expected and independent and EngineSettings.from_dict(settings.to_dict()) == settings)
            rows.append({'stt': stt.provider.value, 'llm': llm.provider.value, 'status': 'PASS' if ok else 'FAIL',
                         'stt_event_count': len(transcription.output.events) if transcription.output else 0,
                         'llm_grounding_status': outcome.status, 'provider_calls': calls,
                         'actual_device': 'simulated', 'cloud_model_resolution': 'not configured or queried'})
    return {'phase': '4A_4B_REGRESSION', 'status': 'OFFLINE_MATRIX_PASS' if len(rows) == 4 and all(x['status'] == 'PASS' for x in rows) and not attempts else 'FAIL',
            'checked_at_utc': datetime.now(timezone.utc).isoformat(), 'python': sys.version.split()[0], 'combinations': rows,
            'network_attempts': len(attempts), 'external_ai_calls': 0, 'real_model_calls': 0,
            'microphone_used': False, 'new_downloads': False,
            'scope': 'Fake routing and v2 grounding replay. Cloud-labelled fakes use explicit synthetic free-only policy records; no real account/model/streaming adapter.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError('Preserve prior observations')
    report = exercise_matrix()
    paths = sorted((ROOT / 'backend').rglob('*.py')) + [Path(__file__).resolve(), ROOT / 'scripts/llm_contract.py',
             ROOT / 'tests/fixtures/synthetic/llm-contract-v2-cases.json', ROOT / 'tests/test_engine_contracts.py',
             ROOT / 'config/engines.local.example.json', ROOT / 'scripts/policy_synthetic_support.py']
    report['source_hashes'] = {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({k: v for k, v in report.items() if k != 'source_hashes'}, ensure_ascii=False, indent=2))
    return 0 if report['status'] == 'OFFLINE_MATRIX_PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
