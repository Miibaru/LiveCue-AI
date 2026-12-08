"""Abrupt-exit SYNTHETIC fixture. Only a new, explicitly named temporary DB."""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.livecue.providers.contracts import Cancellation, Identity
from backend.livecue.security.policy import ALL_TEXT, CallIntent, PolicyGate, Purpose, Scope
from backend.livecue.storage.sqlite_policy import SQLitePolicyStore
from policy_synthetic_support import synthetic_records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--simulate-crash', action='store_true')
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--stage', choices=['reserved', 'admitted', 'before-starter', 'before-commit'], required=True)
    args = parser.parse_args()
    path = args.db.resolve()
    if (not args.simulate_crash or path.exists() or path.name != 'synthetic-policy.db'
            or not path.parent.name.startswith('livecue-4c1-')):
        parser.error('Only explicit abrupt exit with a new synthetic-policy.db in a livecue-4c1-* temporary folder')
    attempts = []
    def deny(*a, **k):
        attempts.append('blocked')
        raise AssertionError('No network in crash fixture')
    with ExitStack() as stack:
        for target in ['socket.create_connection', 'socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo']:
            stack.enter_context(patch(target, side_effect=deny))
        store = SQLitePolicyStore(path)
        gate = PolicyGate(store=store, clock=lambda: 1000.)
        scope = Scope(Purpose.LLM, 'gemini', 'synthetic-project', 'unconfigured', 'unconfigured', 'crash-session', 1)
        auth, records = synthetic_records(scope, paid=True, now=1000, limit=4, max_calls=1)
        for record in records:gate.install(record)
        identity = Identity(scope.session_id, 1, 1, 1, 'crash-request')
        permit = gate.reserve(CallIntent(scope, identity, ALL_TEXT, auth), Cancellation(time.monotonic() + 30, time.monotonic))
        admissions = 0
        def crash():
            print(json.dumps({'stage': args.stage, 'fake_admissions': admissions, 'network_attempts': len(attempts)}), flush=True)
            os._exit(0)  # Deliberately skip Python/SQLite/lease cleanup in this child.
        if args.stage == 'reserved':crash()
        if args.stage == 'before-commit':store._commit = crash
        def starter():
            nonlocal admissions
            if args.stage == 'before-starter':crash()
            admissions += 1
        gate.begin(permit, starter)
        crash()


if __name__ == '__main__':main()
