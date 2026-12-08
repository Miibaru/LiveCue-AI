"""Consent/cost gate with optional durable metadata, simulated transports only.

All amounts are integer accounting units in an explicitly named currency. No
price/free-tier lookup is performed. Admission conservatively consumes the full
estimate, even on cancellation/error, because an admitted call may be billable.
"""

from dataclasses import dataclass, field
from collections import deque
from enum import StrEnum
import math
from threading import RLock
import time
from uuid import uuid4

from ..domain.engines import identifier,GROQ_LLM_MODELS
from ..providers.contracts import Cancellation, Identity


class Purpose(StrEnum):
    STT = 'stt'
    LLM = 'llm'


class DataKind(StrEnum):
    AUDIO = 'audio'
    TEXT = 'text'
    TRANSCRIPT = 'transcript'
    REFERENCE = 'reference'
    EXPERIENCE = 'experience'


ALL_TEXT = frozenset({DataKind.TEXT, DataKind.TRANSCRIPT, DataKind.REFERENCE, DataKind.EXPERIENCE})


class BillingState(StrEnum):
    UNKNOWN = 'unknown'
    VERIFIED_FREE = 'verified_free'
    VERIFIED_PAID = 'verified_paid'


class CostMode(StrEnum):
    FREE_ONLY = 'free_only'
    PAID = 'paid'


def positive(value):
    return type(value) is int and 0 < value <= 10**12


def period(start, end):
    return positive(start) and positive(end) and start < end


def categories(value):
    return type(value) is frozenset and 0 < len(value) <= 5 and all(type(x) is DataKind for x in value)


@dataclass(frozen=True)
class Scope:
    purpose: Purpose
    provider: str
    project: str
    model: str
    model_revision: str
    session_id: str
    config_revision: int

    def __post_init__(self):
        expected = 'gemini_live' if self.purpose is Purpose.STT else 'gemini'
        models=('whisper-large-v3','whisper-large-v3-turbo') if self.purpose is Purpose.STT else GROQ_LLM_MODELS
        model_ok=self.model in models if self.provider=='groq' else identifier(self.model)
        if (type(self.purpose) is not Purpose or self.provider not in (expected,'groq') or not model_ok
                or not all(identifier(x) for x in (self.provider, self.project, self.model_revision))
                or not identifier(self.session_id, 64) or not positive(self.config_revision)):
            raise ValueError('Invalid external policy scope')


@dataclass(frozen=True)
class Consent:
    record_id: str
    scope: Scope
    data_kinds: frozenset[DataKind]
    starts_at: int
    expires_at: int
    user_confirmed: bool

    def __post_init__(self):
        if (not identifier(self.record_id, 64) or type(self.scope) is not Scope or not categories(self.data_kinds)
                or not period(self.starts_at, self.expires_at) or type(self.user_confirmed) is not bool):
            raise ValueError('Invalid consent record')


@dataclass(frozen=True)
class BillingEvidence:
    record_id: str
    scope: Scope
    state: BillingState
    verified_at: int
    expires_at: int
    verification_method: str

    def __post_init__(self):
        if (not identifier(self.record_id, 64) or type(self.scope) is not Scope or type(self.state) is not BillingState
                or not period(self.verified_at, self.expires_at) or not identifier(self.verification_method)):
            raise ValueError('Invalid billing evidence')


@dataclass(frozen=True)
class CostPermission:
    record_id: str
    scope: Scope
    mode: CostMode
    currency: str
    limit_units: int
    max_calls: int
    starts_at: int
    expires_at: int
    user_confirmed: bool

    def __post_init__(self):
        if (not identifier(self.record_id, 64) or type(self.scope) is not Scope or type(self.mode) is not CostMode
                or not identifier(self.currency, 12) or type(self.limit_units) is not int
                or not 0 <= self.limit_units <= 10**12 or not positive(self.max_calls)
                or not period(self.starts_at, self.expires_at) or type(self.user_confirmed) is not bool
                or self.mode is CostMode.FREE_ONLY and self.limit_units != 0
                or self.mode is CostMode.PAID and self.limit_units == 0):
            raise ValueError('Invalid cost permission')


@dataclass(frozen=True)
class ExternalAuthorization:
    """Trusted application metadata, never supplied by a model response."""
    project: str
    consent_id: str
    cost_id: str
    billing_id: str
    estimated_units: int
    currency: str

    def __post_init__(self):
        if (not identifier(self.project) or not all(identifier(x, 64) for x in (self.consent_id, self.cost_id, self.billing_id))
                or type(self.estimated_units) is not int or not 0 <= self.estimated_units <= 10**12
                or not identifier(self.currency, 12)):
            raise ValueError('Invalid external authorization metadata')


@dataclass(frozen=True)
class CallIntent:
    scope: Scope
    identity: Identity
    data_kinds: frozenset[DataKind]
    authorization: ExternalAuthorization

    def __post_init__(self):
        if (type(self.scope) is not Scope or type(self.identity) is not Identity
                or type(self.authorization) is not ExternalAuthorization or not categories(self.data_kinds)
                or not identifier(self.identity.request_id, 64)
                or not identifier(self.identity.session_id, 64) or not positive(self.identity.config_revision)
                or not positive(self.identity.context_revision) or not positive(self.identity.epoch)
                or (self.identity.session_id, self.identity.config_revision) != (self.scope.session_id, self.scope.config_revision)
                or self.authorization.project != self.scope.project
                or self.data_kinds != (frozenset({DataKind.AUDIO}) if self.scope.purpose is Purpose.STT else ALL_TEXT)):
            raise ValueError('Invalid call intent')


class PolicyDenied(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Usage:
    committed_units: int = 0
    held_units: int = 0
    committed_calls: int = 0
    held_calls: int = 0


@dataclass(frozen=True, eq=False)
class Permit:
    nonce: str


@dataclass
class _Reservation:
    permit: Permit
    intent: CallIntent
    cancellation: Cancellation = field(repr=False)
    state: str = 'reserved'


@dataclass(frozen=True)
class StoredRequest:
    nonce: str
    intent: CallIntent
    state: str


@dataclass(frozen=True)
class PolicySnapshot:
    records: tuple = ()
    revoked: tuple = ()
    requests: tuple[StoredRequest, ...] = ()
    last_time: float = 0.


class PolicyGate:
    MAX_RECORDS = 4096
    MAX_REQUESTS = 4096

    def __init__(self, *, clock=time.time, store=None):
        self._clock = clock
        self._last_time = 0.
        self._lock = RLock()
        self._records = {}
        self._revoked = set()
        self._revoked_order = deque()
        self._permits = {}
        self._seen = set()
        self._usage = {}
        self._store = store
        self._unavailable = False
        self._closed = False
        if store is not None:
            try:
                state = store.attach()
                self._records = {(type(r), r.record_id): r for r in state.records}
                types = {t.__name__: t for t in (Consent, CostPermission, BillingEvidence)}
                self._revoked = {(types[kind], record_id) for kind, record_id in state.revoked}
                self._revoked_order = deque(self._revoked)
                self._last_time = state.last_time
                for row in state.requests:
                    if row.state not in {'cancelled', 'finished', 'uncertain'}:
                        raise ValueError('Unrecovered persisted request')
                    token = Cancellation(0., time.monotonic)
                    token.cancel()
                    self._permits[row.nonce] = _Reservation(Permit(row.nonce), row.intent, token, row.state)
                    self._seen.add((row.intent.scope.session_id, row.intent.scope.purpose, row.intent.identity.request_id))
                    if row.state in {'finished', 'uncertain'}:
                        cost_id = row.intent.authorization.cost_id
                        usage = self.usage(cost_id)
                        self._usage[cost_id] = Usage(usage.committed_units + row.intent.authorization.estimated_units,
                                                     0, usage.committed_calls + 1, 0)
            except Exception:
                self._unavailable = True
                # A failed second attach must not close the first gate's store.
                raise PolicyDenied('policy_storage_unavailable') from None

    def _require_available(self):
        if self._unavailable:
            raise PolicyDenied('policy_storage_unavailable')
        if self._closed:
            raise PolicyDenied('policy_gate_closed')

    def _snapshot(self):
        return PolicySnapshot(tuple(self._records.values()),
                              tuple(sorted((kind.__name__, record_id) for kind, record_id in self._revoked)),
                              tuple(StoredRequest(nonce, row.intent, row.state) for nonce, row in self._permits.items()),
                              self._last_time)

    def _persist(self):
        self._require_available()
        if self._store is not None:
            try:
                self._store.save(self._snapshot())
            except Exception:
                self._unavailable = True
                for _, token in self._active_tokens():
                    token.cancel()
                raise PolicyDenied('policy_storage_unavailable') from None

    def _active_tokens(self):
        return tuple((row.state, row.cancellation) for row in self._permits.values())

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed = True
                for _, token in self._active_tokens():
                    token.cancel()
                if self._store is not None:
                    self._store.close()

    def install(self, record):
        """Trusted control-plane operation; not authentication or user consent UI."""
        if type(record) not in {Consent, CostPermission, BillingEvidence}:
            raise ValueError('Unknown policy record type')
        key = (type(record), record.record_id)
        with self._lock:
            self._require_available()
            self._now()
            if key in self._records or key in self._revoked or len(self._records) >= self.MAX_RECORDS:
                raise ValueError('Policy record ID reused or capacity exceeded')
            self._records[key] = record
            self._persist()

    def _collect(self, now):
        # Persisted requests still need their original records for validation and
        # accounting on restore. Request history already has MAX_REQUESTS bound.
        pinned = set()
        for row in self._permits.values():
            auth = row.intent.authorization
            pinned.update(((Consent, auth.consent_id), (CostPermission, auth.cost_id),
                           (BillingEvidence, auth.billing_id)))
        for key, record in tuple(self._records.items()):
            if key not in pinned and (key in self._revoked or record.expires_at <= now):
                del self._records[key]
                if key[0] is CostPermission:self._usage.pop(key[1], None)
        # Trusted installers must issue fresh random IDs (as GroqSession does).
        # Evicting an old tombstone never restores its absent record/authority.
        for _ in range(len(self._revoked_order)):
            if len(self._revoked) <= self.MAX_RECORDS:break
            key = self._revoked_order.popleft()
            if key in pinned:self._revoked_order.append(key)
            else:self._revoked.discard(key)

    def _now(self):
        self._require_available()
        value = self._clock()
        if type(value) not in {float, int} or not math.isfinite(value) or value < self._last_time:
            raise PolicyDenied('invalid_or_rollback_clock')
        self._last_time = value
        self._collect(value)
        # Preserve the observed wall-clock floor even on denied/expired calls.
        self._persist()
        return value

    def _eligible(self, intent, cancellation):
        if cancellation.cancelled:
            raise PolicyDenied('cancelled')
        now = self._now()
        auth = intent.authorization
        records = []
        for kind, record_id in [(Consent, auth.consent_id), (CostPermission, auth.cost_id), (BillingEvidence, auth.billing_id)]:
            key = (kind, record_id)
            if key in self._revoked:
                raise PolicyDenied('revoked_' + kind.__name__.lower())
            record = self._records.get(key)
            if record is None:
                raise PolicyDenied('missing_' + kind.__name__.lower())
            if record.scope != intent.scope:
                raise PolicyDenied('scope_mismatch')
            start = record.verified_at if kind is BillingEvidence else record.starts_at
            if not start <= now < record.expires_at:
                raise PolicyDenied('inactive_' + kind.__name__.lower())
            records.append(record)
        consent, cost, billing = records
        if not consent.user_confirmed or not cost.user_confirmed:
            raise PolicyDenied('user_confirmation_required')
        if not intent.data_kinds <= consent.data_kinds:
            raise PolicyDenied('data_scope_denied')
        if billing.state is BillingState.UNKNOWN:
            raise PolicyDenied('billing_unknown')
        if intent.scope.provider=='groq' and cost.mode is not CostMode.FREE_ONLY:
            raise PolicyDenied('groq_free_only_required')
        if auth.currency != cost.currency:
            raise PolicyDenied('currency_mismatch')
        if cost.mode is CostMode.FREE_ONLY:
            if billing.state is not BillingState.VERIFIED_FREE or auth.estimated_units != 0:
                raise PolicyDenied('free_only_required')
        elif billing.state is not BillingState.VERIFIED_PAID or auth.estimated_units <= 0:
            raise PolicyDenied('paid_bound_required')
        return cost

    def usage(self, cost_id):
        with self._lock:
            return self._usage.get(cost_id, Usage())

    def reserve(self, intent, cancellation):
        if type(intent) is not CallIntent or type(cancellation) is not Cancellation:
            raise PolicyDenied('invalid_intent')
        with self._lock:
            cost = self._eligible(intent, cancellation)
            key = (intent.scope.session_id, intent.scope.purpose, intent.identity.request_id)
            if key in self._seen:
                raise PolicyDenied('duplicate_request')
            if len(self._permits) >= self.MAX_REQUESTS:
                raise PolicyDenied('policy_request_limit')
            usage = self.usage(cost.record_id)
            units = intent.authorization.estimated_units
            if usage.committed_units + usage.held_units + units > cost.limit_units:
                raise PolicyDenied('budget_exceeded')
            if usage.committed_calls + usage.held_calls + 1 > cost.max_calls:
                raise PolicyDenied('call_limit_exceeded')
            permit = Permit(uuid4().hex)
            self._permits[permit.nonce] = _Reservation(permit, intent, cancellation)
            self._seen.add(key)
            self._usage[cost.record_id] = Usage(usage.committed_units, usage.held_units + units,
                                               usage.committed_calls, usage.held_calls + 1)
            self._persist()
            return permit

    def _registered(self, permit):
        self._require_available()
        record = self._permits.get(permit.nonce) if type(permit) is Permit else None
        if record is None or record.permit is not permit:
            raise PolicyDenied('invalid_permit')
        return record

    def _release(self, permit, *, persist=True):
        cost_id = permit.intent.authorization.cost_id
        usage = self.usage(cost_id)
        self._usage[cost_id] = Usage(usage.committed_units, usage.held_units - permit.intent.authorization.estimated_units,
                                     usage.committed_calls, usage.held_calls - 1)
        permit.state = 'cancelled'
        permit.cancellation.cancel()
        if persist:
            self._persist()

    def abort(self, permit):
        with self._lock:
            permit = self._registered(permit)
            if permit.state == 'reserved':
                self._release(permit)
                return True
            if permit.state == 'started':
                permit.cancellation.cancel()
            return False

    def begin(self, permit, starter):
        """Serialize policy revocation with short, nonblocking transport admission.

        starter must only admit/start work and return a handle. Blocking response
        consumption happens outside this lock. No real transport is enabled here.
        """
        with self._lock:
            permit = self._registered(permit)
            if permit.state != 'reserved':
                raise PolicyDenied('permit_used_or_cancelled')
            try:
                self._eligible(permit.intent, permit.cancellation)
            except PolicyDenied:
                self._release(permit)
                raise
            cost_id = permit.intent.authorization.cost_id
            usage = self.usage(cost_id)
            units = permit.intent.authorization.estimated_units
            self._usage[cost_id] = Usage(usage.committed_units + units, usage.held_units - units,
                                         usage.committed_calls + 1, usage.held_calls - 1)
            permit.state = 'started'
            # Durable admission is committed before any provider starter runs.
            self._persist()
            try:
                return starter()
            except Exception:
                # May already have transmitted: do not refund or copy exception.
                permit.state = 'finished'
                permit.cancellation.cancel()
                self._persist()
                raise

    def finish(self, permit):
        with self._lock:
            permit = self._registered(permit)
            if permit.state != 'started':
                return False
            permit.state = 'finished'
            accepted = True
            try:
                self._eligible(permit.intent, permit.cancellation)
            except PolicyDenied:
                permit.cancellation.cancel()
                accepted = False
            self._persist()
            return accepted

    def revoke(self, record_type, record_id):
        with self._lock:
            self._require_available()
            key = (record_type, record_id)
            if key not in self._records:
                return False
            if key not in self._revoked:
                self._revoked.add(key)
                self._revoked_order.append(key)
            for permit in self._permits.values():
                auth = permit.intent.authorization
                target = {Consent: auth.consent_id, CostPermission: auth.cost_id, BillingEvidence: auth.billing_id}.get(record_type)
                if target == record_id and permit.state in {'reserved', 'started'}:
                    if permit.state == 'reserved':
                        self._release(permit, persist=False)
                    else:
                        permit.cancellation.cancel()
            self._collect(self._last_time)
            self._persist()
            return True
