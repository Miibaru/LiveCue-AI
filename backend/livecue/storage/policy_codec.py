"""Strict bounded metadata codec; no payload/audio/credentials are persisted."""

from dataclasses import asdict
import json
import math
import re

from ..providers.contracts import Identity
from ..domain.engines import identifier
from ..security.policy import (BillingEvidence, BillingState, CallIntent, Consent, CostMode, CostPermission,
    DataKind, ExternalAuthorization, PolicySnapshot, Purpose, Scope, StoredRequest)

MAX_BYTES = 16 * 1024 * 1024
TYPES = {t.__name__: t for t in (Consent, CostPermission, BillingEvidence)}
STATES = {'reserved', 'started', 'finished', 'cancelled', 'uncertain'}


def scope_from(value):
    return Scope(**{**value, 'purpose': Purpose(value['purpose'])})


def kinds_from(value):
    if type(value) is not list or len(value) != len(set(value)):
        raise ValueError('Invalid category list')
    return frozenset(DataKind(x) for x in value)


def record_from(value):
    if type(value) is not dict or set(value) != {'kind', 'record'} or value['kind'] not in TYPES:
        raise ValueError('Invalid record envelope')
    row = value['record']
    fields = {**row, 'scope': scope_from(row['scope'])}
    if value['kind'] == 'Consent':fields['data_kinds'] = kinds_from(row['data_kinds'])
    if value['kind'] == 'CostPermission':fields['mode'] = CostMode(row['mode'])
    if value['kind'] == 'BillingEvidence':fields['state'] = BillingState(row['state'])
    return TYPES[value['kind']](**fields)


def intent_from(row):
    return CallIntent(**{**row, 'scope': scope_from(row['scope']), 'identity': Identity(**row['identity']),
                         'data_kinds': kinds_from(row['data_kinds']),
                         'authorization': ExternalAuthorization(**row['authorization'])})


def validate(state):
    if (type(state) is not PolicySnapshot or type(state.records) is not tuple or type(state.requests) is not tuple
            or type(state.revoked) is not tuple or len(state.records) > 4096 or len(state.requests) > 4096
            or type(state.last_time) not in {float, int} or not math.isfinite(state.last_time) or state.last_time < 0):
        raise ValueError('Invalid bounded policy snapshot')
    catalog = {}
    for record in state.records:
        if type(record).__name__ not in TYPES or type(record) is not TYPES[type(record).__name__]:
            raise ValueError('Invalid policy record')
        key = (type(record).__name__, record.record_id)
        if key in catalog:raise ValueError('Duplicate policy ID')
        catalog[key] = record
    # Tombstones may outlive reclaimed records; legacy snapshots with both are
    # still valid. Requests below continue to require their full record history.
    if (len(state.revoked) > 4096 or any(type(key) is not tuple or len(key) != 2
            or key[0] not in TYPES or not identifier(key[1],64) for key in state.revoked)
            or len(set(state.revoked)) != len(state.revoked)):
        raise ValueError('Invalid revocation')
    seen, nonces, totals = set(), set(), {}
    for row in state.requests:
        if (type(row) is not StoredRequest or type(row.nonce) is not str
                or re.fullmatch(r'[0-9a-f]{32}', row.nonce) is None or row.nonce in nonces
                or row.state not in STATES or type(row.intent) is not CallIntent):
            raise ValueError('Invalid persisted request')
        intent = row.intent; auth = intent.authorization
        key = (intent.scope.session_id, intent.scope.purpose, intent.identity.request_id)
        if key in seen:raise ValueError('Duplicate persisted request ID')
        seen.add(key);nonces.add(row.nonce)
        consent = catalog[('Consent', auth.consent_id)]
        cost = catalog[('CostPermission', auth.cost_id)]
        billing = catalog[('BillingEvidence', auth.billing_id)]
        if (any(r.scope != intent.scope for r in (consent, cost, billing)) or not consent.user_confirmed
                or not cost.user_confirmed or not intent.data_kinds <= consent.data_kinds or auth.currency != cost.currency
                or cost.mode is CostMode.FREE_ONLY and (auth.estimated_units != 0 or billing.state is not BillingState.VERIFIED_FREE)
                or cost.mode is CostMode.PAID and (auth.estimated_units <= 0 or billing.state is not BillingState.VERIFIED_PAID)):
            raise ValueError('Inconsistent persisted authorization')
        if row.state != 'cancelled':
            units, calls = totals.get(auth.cost_id, (0, 0))
            totals[auth.cost_id] = units + auth.estimated_units, calls + 1
    for cost_id, (units, calls) in totals.items():
        cost = catalog[('CostPermission', cost_id)]
        if units > cost.limit_units or calls > cost.max_calls:raise ValueError('Persisted budget overflow')
    return state


def encode(state):
    validate(state)
    data = {'format': 1, 'records': [{'kind': type(r).__name__, 'record': asdict(r)} for r in state.records],
            'revoked': state.revoked, 'requests': [asdict(r) for r in state.requests], 'last_time': state.last_time}
    def default(value):
        if type(value) is frozenset:return sorted(value)
        raise ValueError('Unsupported metadata type')
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False, default=default)
    if len(raw.encode('utf-8')) > MAX_BYTES:raise ValueError('Policy snapshot too large')
    return raw


def decode(raw):
    if type(raw) is not str or len(raw.encode('utf-8')) > MAX_BYTES:raise ValueError('Policy snapshot too large')
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:raise ValueError('Duplicate JSON key')
            value[key] = item
        return value
    def constant(value):raise ValueError('Nonfinite JSON number')
    data = json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
    if type(data) is not dict or set(data) != {'format', 'records', 'revoked', 'requests', 'last_time'} or type(data['format']) is not int or data['format'] != 1:
        raise ValueError('Unknown snapshot format')
    if any(type(data[key]) is not list or len(data[key]) > 4096 for key in ('records', 'revoked', 'requests')):
        raise ValueError('Invalid bounded metadata list')
    records = tuple(record_from(r) for r in data['records'])
    revoked = tuple(tuple(r) for r in data['revoked'])
    requests = tuple(StoredRequest(**{**r, 'intent': intent_from(r['intent'])}) for r in data['requests'])
    return validate(PolicySnapshot(records, revoked, requests, data['last_time']))
