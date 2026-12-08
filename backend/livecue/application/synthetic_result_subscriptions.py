"""Offline synthetic subscription metadata, never result delivery permission.

No payload, callback, socket, AI call or private result export is accepted.
Lock order: book -> message gate -> registry -> session.
"""
from dataclasses import dataclass,field
import hashlib
import math
from threading import RLock
import time

from .engine_session import EngineSession
from ..providers.contracts import Cancellation
from ..security.device_json import ResultTopic,decode_device_json
from ..security.device_messages import OfflineMessageGate,DeviceMessageKind
from ..security.pairing import PairingRegistry,DeviceScope


class SyntheticSubscriptionDenied(ValueError):
    def __init__(self):super().__init__('synthetic_subscription_unavailable')


@dataclass(frozen=True)
class SyntheticSubscription:
    session_id:str=field(repr=False)
    connection_id:str=field(repr=False)
    request_id:str=field(repr=False)
    topics:tuple[ResultTopic,...]
    policy_revision:int


@dataclass(frozen=True)
class SyntheticSubscriptionObservation:
    topic:ResultTopic
    config_revision:int
    context_revision:int
    epoch:int
    policy_revision:int
    disposition:str='metadata_only_no_delivery'


@dataclass(frozen=True)
class SyntheticSubscriptionsStatus:
    active:bool
    allowed_topics:tuple[ResultTopic,...]
    policy_revision:int
    issued_requests:int
    closed:bool
    reason:str


class SyntheticResultSubscriptions:
    MAX_REQUESTS=64

    def __init__(self,session,registry,*,clock=time.monotonic):
        if type(session) is not EngineSession or type(registry) is not PairingRegistry or not callable(clock):raise SyntheticSubscriptionDenied()
        self._session=session;self._registry=registry;self._session_id=session.snapshot().session_id
        self._lock=RLock();self._clock=clock;self._last_clock=None;self._closed=False
        self._allowed=frozenset();self._deadline=None;self._revision=0;self._requests=set()
        self._active=None;self._gate=None;self._expected=None;self._digest=None;self._reason='disabled'

    def _invalidate(self,reason):
        self._active=None;self._gate=None;self._expected=None;self._digest=None;self._reason=reason

    def _disable(self,reason):
        self._allowed=frozenset();self._deadline=None;self._revision=min(self._revision+1,2**63-1);self._invalidate(reason)
        if self._revision>=2**63-1:self._closed=True

    def _now(self):
        try:
            value=self._clock()
            if (type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=1e12
                    or self._last_clock is not None and value<self._last_clock):raise ValueError()
        except Exception:
            self._disable('clock_invalid');self._closed=True;raise SyntheticSubscriptionDenied() from None
        self._last_clock=value;return value

    def _live_policy(self):
        if self._closed or not self._allowed:raise SyntheticSubscriptionDenied()
        if self._now()>=self._deadline:
            self._disable('policy_expired');raise SyntheticSubscriptionDenied()

    def allow_synthetic_topics(self,topics,*,user_confirmed=False,ttl=60):
        """Trusted local synthetic choice only, never a wire confirmation flag."""
        if (user_confirmed is not True or type(topics) is not frozenset or not 1<=len(topics)<=3
                or any(type(topic) is not ResultTopic for topic in topics)
                or type(ttl) not in (int,float) or not math.isfinite(ttl) or not 1<=ttl<=300):raise SyntheticSubscriptionDenied()
        with self._lock:
            if self._closed:raise SyntheticSubscriptionDenied()
            now=self._now();self._disable('policy_changed')
            if self._closed:raise SyntheticSubscriptionDenied()
            self._allowed=topics;self._deadline=now+ttl;self._reason='synthetic_topics_allowed'

    def disable_synthetic_topics(self):
        with self._lock:self._disable('disabled')

    def _bound_gate(self,gate):
        if (type(gate) is not OfflineMessageGate or gate._registry is not self._registry
                or gate._session_id!=self._session_id):raise SyntheticSubscriptionDenied()

    def subscribe_synthetic(self,gate,wire,cancellation):
        self._bound_gate(gate)
        if type(cancellation) is not Cancellation:raise SyntheticSubscriptionDenied()
        try:
            decoded=decode_device_json(wire);message=decoded.message;subscription=decoded.subscription
            if message.kind is not DeviceMessageKind.RESULTS or subscription is None or message.session_id!=self._session_id:
                raise SyntheticSubscriptionDenied()
            digest=hashlib.sha256(message.payload).digest()
            with self._lock:
                self._live_policy()
                if not set(subscription.topics)<=self._allowed:raise SyntheticSubscriptionDenied()
                policy_revision=self._revision
                def consume(ack,decision,guard):
                    self._live_policy();expected=self._session.snapshot();returned=[]
                    retry=(self._active is not None and gate is self._gate and message.request_id==self._active.request_id)
                    if retry:
                        if digest!=self._digest:raise SyntheticSubscriptionDenied()
                        if expected!=self._expected:
                            self._invalidate('session_changed');raise SyntheticSubscriptionDenied()
                    else:
                        if message.request_id in self._requests or len(self._requests)>=self.MAX_REQUESTS:raise SyntheticSubscriptionDenied()
                        # Authenticated attempt is reserved before mutation, even
                        # if final cancellation/permission/state becomes unknown.
                        self._requests.add(message.request_id)
                    def commit():
                        self._live_policy()
                        if policy_revision!=self._revision or not guard() or cancellation.cancelled:raise SyntheticSubscriptionDenied()
                        if retry:
                            if self._active is None:raise SyntheticSubscriptionDenied()
                            returned.append(self._active);return
                        handle=SyntheticSubscription(self._session_id,message.connection_id,message.request_id,subscription.topics,self._revision)
                        self._active=handle;self._gate=gate;self._expected=expected;self._digest=digest;self._reason='active_synthetic_only'
                        returned.append(handle)
                    if not self._session.commit_local_if_current(expected,cancellation,commit):raise SyntheticSubscriptionDenied()
                    return returned[0]
                return gate.with_message_access(message,cancellation,consume)
        except Exception:raise SyntheticSubscriptionDenied() from None

    def observe_synthetic(self,handle,topic,cancellation):
        """Returns metadata only; never use this observation as an export permit."""
        with self._lock:
            if (type(handle) is not SyntheticSubscription or handle is not self._active or type(topic) is not ResultTopic
                    or topic not in handle.topics):raise SyntheticSubscriptionDenied()
            try:
                self._live_policy();returned=[];expected=self._expected;policy_revision=self._revision
                def consume(decision,guard):
                    def commit():
                        self._live_policy()
                        if (handle is not self._active or policy_revision!=self._revision or not set(handle.topics)<=self._allowed
                                or not guard() or cancellation.cancelled):raise SyntheticSubscriptionDenied()
                        returned.append(SyntheticSubscriptionObservation(topic,expected.config_revision,expected.context_revision,
                            expected.epoch,policy_revision))
                    if not self._session.commit_local_if_current(expected,cancellation,commit):raise SyntheticSubscriptionDenied()
                self._gate.with_current_access(DeviceScope.RESULTS,cancellation,consume)
                return returned[0]
            except Exception:
                if self._active is handle:self._invalidate('current_subscription_unavailable')
                raise SyntheticSubscriptionDenied() from None

    def poll_synthetic(self,cancellation):
        with self._lock:
            if self._allowed:
                try:self._live_policy()
                except SyntheticSubscriptionDenied:pass
            if self._active is not None:
                try:self.observe_synthetic(self._active,self._active.topics[0],cancellation)
                except SyntheticSubscriptionDenied:pass
            return self.status()

    def status(self):
        with self._lock:
            return SyntheticSubscriptionsStatus(self._active is not None,tuple(sorted(self._allowed,key=lambda topic:topic.value)),
                self._revision,len(self._requests),self._closed,self._reason)

    def close(self):
        with self._lock:self._closed=True;self._disable('closed');self._requests.clear()
