"""Offline synthetic policy cases. TEST amounts are not prices or real approvals."""

import argparse
from contextlib import ExitStack
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.livecue.providers.contracts import Cancellation, Identity
from backend.livecue.security.policy import (ALL_TEXT, BillingEvidence, BillingState, CallIntent, Consent,
    CostPermission, DataKind, PolicyDenied, PolicyGate, Purpose, Scope)
from policy_synthetic_support import synthetic_records


def exercise_cases():
    cases = []
    # Transform only trusted synthetic test records; no account is queried.
    for paid in (False, True):
        cases.append((f'allow-{paid}', paid, None, lambda a, r: (a, r), True))
        for missing in range(3):
            cases.append((f'missing-{paid}-{missing}', paid, None,
                          lambda a, r, missing=missing: (a, tuple(x for i, x in enumerate(r) if i != missing)), False))
        for index in range(3):
            for field in ['project', 'model', 'model_revision', 'config_revision', 'session_id']:
                def changed(a, records, index=index, field=field):
                    scope = records[index].scope
                    scope = replace(scope, **{field: scope.config_revision + 1 if field == 'config_revision' else 'other-synthetic'})
                    return a, tuple(replace(r, scope=scope) if i == index else r for i, r in enumerate(records))
                cases.append((f'scope-{paid}-{index}-{field}', paid, None, changed, False))
        for index in (0, 1):
            cases.append((f'unconfirmed-{paid}-{index}', paid, None,
                          lambda a, r, index=index: (a, tuple(replace(x, user_confirmed=False) if i == index else x for i, x in enumerate(r))), False))
        for index in range(3):
            cases.append((f'expired-{paid}-{index}', paid, None,
                          lambda a, r, index=index: (a, tuple(replace(x, expires_at=1000) if i == index else x for i, x in enumerate(r))), False))
            cases.append((f'revoked-{paid}-{index}', paid, index, lambda a, r: (a, r), False))
            cases.append((f'future-{paid}-{index}', paid, None,
                          lambda a, r, index=index: (a, tuple(replace(x, **{'verified_at' if i == 2 else 'starts_at': 1001})
                                                    if i == index else x for i, x in enumerate(r))), False))
        cases.append((f'billing-unknown-{paid}', paid, None,
                      lambda a, r: (a, (r[0], r[1], replace(r[2], state=BillingState.UNKNOWN))), False))
        cases.append((f'currency-{paid}', paid, None, lambda a, r: (replace(a, currency='OTHER'), r), False))
        cases.append((f'data-scope-{paid}', paid, None,
                      lambda a, r: (a, (replace(r[0], data_kinds=frozenset({DataKind.TEXT})), r[1], r[2])), False))
    cases.extend([
        ('free-to-paid-forbidden', False, None, lambda a, r: (a, (r[0], r[1], replace(r[2], state=BillingState.VERIFIED_PAID))), False),
        ('paid-with-free-evidence', True, None, lambda a, r: (a, (r[0], r[1], replace(r[2], state=BillingState.VERIFIED_FREE))), False),
        ('unknown-paid-upper-bound', True, None, lambda a, r: (replace(a, estimated_units=0), r), False),
        ('positive-cost-in-free-mode', False, None, lambda a, r: (replace(a, estimated_units=1), r), False),
        ('budget-too-small', True, None, lambda a, r: (a, (r[0], replace(r[1], limit_units=3), r[2])), False),
    ])
    attempts = []
    def deny(*args, **kwargs):
        attempts.append('blocked')
        raise AssertionError('Network forbidden')
    rows = []
    with ExitStack() as stack:
        for target in ['socket.create_connection', 'socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo']:
            stack.enter_context(patch(target, side_effect=deny))
        for case_id, paid, revoked, change, allowed in cases:
            gate = PolicyGate(clock=lambda: 1000.)
            scope = Scope(Purpose.LLM, 'gemini', 'synthetic-project', 'unconfigured', 'unconfigured', 'synthetic-session', 1)
            auth, records = synthetic_records(scope, paid=paid, now=1000)
            auth, records = change(auth, records)
            for record in records:
                gate.install(record)
            if revoked is not None:
                gate.revoke(type(records[revoked]), records[revoked].record_id)
            identity = Identity(scope.session_id, 1, 1, 1, 'synthetic-request')
            intent = CallIntent(scope, identity, ALL_TEXT, auth)
            token = Cancellation(time.monotonic() + 5, time.monotonic)
            calls = []
            code = 'allowed'
            try:
                permit = gate.reserve(intent, token)
                gate.begin(permit, lambda: calls.append('fake-admitted'))
                ok = gate.finish(permit)
            except PolicyDenied as exc:
                code = exc.code
                ok = False
            passed = ok == allowed and len(calls) == int(allowed)
            rows.append({'case': case_id, 'status': 'PASS' if passed else 'FAIL', 'expected_allowed': allowed,
                         'decision': code, 'fake_admissions': len(calls), 'usage': asdict(gate.usage(auth.cost_id))})
    return {'phase': '4B', 'status': 'OFFLINE_POLICY_CASES_PASS' if all(x['status'] == 'PASS' for x in rows) and not attempts else 'FAIL',
            'checked_at_utc': datetime.now(timezone.utc).isoformat(), 'python': sys.version.split()[0],
            'cases': rows, 'case_count': len(rows), 'denied_case_count': sum(not x['expected_allowed'] for x in rows),
            'unauthorized_fake_admissions': sum(x['fake_admissions'] for x in rows if not x['expected_allowed']),
            'authorized_fake_admissions': sum(x['fake_admissions'] for x in rows if x['expected_allowed']),
            'network_attempts': len(attempts), 'external_ai_calls': 0, 'actual_account_queries': 0, 'real_model_calls': 0,
            'scope': 'Invented records, projects, verification flags, currency TEST and integer upper bounds. No real user approval or billing verification; concurrency/integration tested separately.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError('Preserve previous evidence')
    report = exercise_cases()
    paths = sorted((ROOT / 'backend').rglob('*.py')) + [Path(__file__).resolve(), ROOT / 'scripts/policy_synthetic_support.py',
             ROOT / 'tests/test_policy_gate.py', ROOT / 'tests/test_engine_contracts.py', ROOT / 'scripts/check_engine_contracts.py']
    report['source_hashes'] = {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({k: v for k, v in report.items() if k not in {'source_hashes', 'cases'}}, ensure_ascii=False, indent=2))
    return 0 if report['status'] == 'OFFLINE_POLICY_CASES_PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
