"""Explicit SYNTHETIC permissions for offline tests, never real user approvals.

Do not import this helper from backend code. All evidence, project/model IDs,
currency TEST and confirmation flags below describe invented test conditions.
"""

import time

from backend.livecue.security.policy import (ALL_TEXT, BillingEvidence, BillingState, Consent, CostMode,
    CostPermission, DataKind, ExternalAuthorization, Purpose, Scope)


def synthetic_records(scope, prefix='synthetic', *, paid=False, now=None, limit=16, max_calls=16):
    now = int(time.time()) if now is None else now
    kinds = frozenset({DataKind.AUDIO}) if scope.purpose is Purpose.STT else ALL_TEXT
    records = (Consent(prefix + '-consent', scope, kinds, now - 1, now + 600, True),
               CostPermission(prefix + '-cost', scope, CostMode.PAID if paid else CostMode.FREE_ONLY,
                              'TEST', limit if paid else 0, max_calls, now - 1, now + 600, True),
               BillingEvidence(prefix + '-billing', scope, BillingState.VERIFIED_PAID if paid else BillingState.VERIFIED_FREE,
                               now - 1, now + 600, 'synthetic-only-no-account-query'))
    return ExternalAuthorization(scope.project, records[0].record_id, records[1].record_id,
                                 records[2].record_id, 4 if paid else 0, 'TEST'), records


def install_synthetic_permission(gate, snapshot, kind, prefix):
    settings = getattr(snapshot.settings, kind)
    scope = Scope(Purpose(kind), settings.provider.value, 'synthetic-project', settings.model,
                  settings.revision, snapshot.session_id, snapshot.config_revision)
    auth, records = synthetic_records(scope, prefix)
    for record in records:
        gate.install(record)
    return auth
