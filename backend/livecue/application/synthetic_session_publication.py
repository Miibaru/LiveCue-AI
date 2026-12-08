"""Worker-owned, single-use synthetic session-state publication fence.

prepare issues inert metadata. release is the final local handoff after current
RESULTS authority, local policy, cancellation and exact session snapshot checks.
No socket, provider, content, persistence, callback or existing subscription
observation can supply authorization. Lock order: publisher -> gate -> registry
-> session. Returned bytes are already handed off; later changes cannot unsend
bytes. A future transport must bound/clear its own pending handoff separately.
"""
import asyncio
from dataclasses import dataclass,field
import hashlib
import json
import math
from threading import RLock,current_thread,main_thread
import time

from .engine_session import EngineSession,Snapshot
from .session_state_v2 import SessionStateVersion,CloudTransferSnapshot,CloudTransferChanged,encode as encode_v2
from ..security.pairing import PairingRegistry,DeviceScope
from ..security.device_messages import OfflineMessageGate,DeviceMessageKind
from ..security.device_json import ResultTopic,decode_device_json
from ..providers.contracts import Cancellation


class SessionPublicationDenied(ValueError):
    def __init__(self):super().__init__('synthetic_session_state_unavailable')


class SessionPublicationDiscarded(SessionPublicationDenied):
    """A consumed SYNC that publishes nothing and leaves the link usable."""


@dataclass(frozen=True)
class StatePublication:
    request_sequence:int
    publication_sequence:int
    policy_revision:int
    request_id:str=field(repr=False)
    connection_id:str=field(repr=False)
    expected:Snapshot=field(repr=False)
    state_version:int=field(default=1,repr=False)
    cloud:CloudTransferSnapshot|None=field(default=None,repr=False)
    cloud_reader:object=field(default=None,repr=False,compare=False)


class SyntheticSessionStatePublisher:
    MAX_REQUESTS=4096
    MAX_BYTES=1024
    def __init__(self,session,registry,*,synthetic_mode=False,local_mode=False,clock=time.monotonic):
        if ((synthetic_mode is True)==(local_mode is True) or type(session) is not EngineSession or type(registry) is not PairingRegistry
                or not callable(clock)):raise SessionPublicationDenied()
        self._synthetic=synthetic_mode is True
        self._session=session;self._registry=registry;self._session_id=session.snapshot().session_id
        self._lock=RLock();self._clock=clock;self._last_clock=None;self._owner=None
        self._enabled=False;self._closed=False;self._deadline=0.;self._revision=0;self._sequence=0
        self._requests=set();self._issued=None;self._token=None;self._gate=None

    def _drop(self):self._issued=None;self._token=None;self._gate=None
    def _disable(self):
        self._enabled=False;self._deadline=0.;self._revision=min(self._revision+1,2**63-1);self._drop()
        if self._revision>=2**63-1:self._closed=True
    def _now(self):
        try:
            value=self._clock()
            if (type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=1e12
                    or self._last_clock is not None and value<self._last_clock):raise ValueError()
        except Exception:
            self._disable();self._closed=True;raise SessionPublicationDenied() from None
        self._last_clock=value;return value
    def _live(self):
        if self._closed or not self._enabled:raise SessionPublicationDenied()
        if self._now()>=self._deadline:self._disable();raise SessionPublicationDenied()
    @staticmethod
    def _background():
        if current_thread() is main_thread():raise SessionPublicationDenied()
        try:asyncio.get_running_loop()
        except RuntimeError:return
        raise SessionPublicationDenied()
    def _owned(self):
        self._background()
        if self._owner is not None and current_thread() is not self._owner:raise SessionPublicationDenied()
    def allow(self,*,user_confirmed=False,ttl=60):
        if user_confirmed is not True or type(ttl) not in (int,float) or not math.isfinite(ttl) or not 1<=ttl<=(300 if self._synthetic else 1800):
            raise SessionPublicationDenied()
        with self._lock:
            if self._closed:raise SessionPublicationDenied()
            now=self._now();self._disable()
            if self._closed:raise SessionPublicationDenied()
            self._enabled=True;self._deadline=now+ttl
    def disable(self):
        with self._lock:self._disable()
    def close(self):
        with self._lock:self._disable();self._closed=True
    def metadata(self):
        with self._lock:return dict(enabled=self._enabled,closed=self._closed,policy_revision=self._revision,
                                    issued_requests=len(self._requests),pending=self._issued is not None,publication_sequence=self._sequence)
    def policy_current(self,revision):
        """Local policy metadata only; not a registry/session authorization read."""
        with self._lock:
            try:self._live();return type(revision) is int and revision==self._revision
            except SessionPublicationDenied:return False
    def prepare(self,gate,wire,cancellation,*,negotiation=None,cloud_transfer=None):
        self._owned()
        if (type(gate) is not OfflineMessageGate or gate._registry is not self._registry or gate._session_id!=self._session_id
                or type(cancellation) is not Cancellation or negotiation is not None and
                (type(negotiation) is not SessionStateVersion or not callable(cloud_transfer))):raise SessionPublicationDenied()
        try:
            frame=decode_device_json(wire);message=frame.message
            if (message.kind is not DeviceMessageKind.RESULTS or frame.subscription is None
                    or frame.subscription.topics!=(ResultTopic.SESSION,) or message.session_id!=self._session_id
                    or message.connection_id!=gate._connection.connection_id):
                raise SessionPublicationDenied()
            digest=hashlib.sha256(message.request_id.encode('ascii')).digest()
            with self._lock:
                self._owned();self._live()
                if self._issued is not None:raise SessionPublicationDenied()
                if digest not in self._requests and (len(self._requests)>=self.MAX_REQUESTS or self._sequence>=2**63-1):raise SessionPublicationDenied()
                returned=[];revision=self._revision
                def current_authority():
                    self._live()
                    if revision!=self._revision:raise SessionPublicationDenied()
                    # Fresh token is ONLY a current-permission metadata probe, never a publication permit.
                    probe=Cancellation(time.monotonic()+1,time.monotonic)
                    if gate.with_current_access(DeviceScope.RESULTS,probe,lambda d,g:g()) is not True:raise SessionPublicationDenied()
                    current=self._session.snapshot()
                    if current.closed or current.session_id!=self._session_id:raise SessionPublicationDenied()
                if cancellation.cancelled:
                    current_authority();gate.consume_cancelled(message,cancellation);raise SessionPublicationDiscarded()
                def authorized(ack,decision,guard):
                    # The gate must validate the exact cached signature before duplicate suppression.
                    if digest in self._requests:return None
                    if len(self._requests)>=self.MAX_REQUESTS or self._sequence>=2**63-1:raise SessionPublicationDenied()
                    expected=self._session.snapshot()
                    if expected.session_id!=self._session_id:raise SessionPublicationDenied()
                    def admit():
                        self._live()
                        if cancellation.cancelled:raise SessionPublicationDiscarded()
                        if not guard() or revision!=self._revision:raise SessionPublicationDenied()
                        version=1 if negotiation is None else negotiation.choose(message,frame.subscription.session_state_version)
                        def issue(cloud=None):
                            if version==2 and type(cloud) is not CloudTransferSnapshot:raise SessionPublicationDenied()
                            if (version==2 and cloud.lifetime.cancelled or cancellation.cancelled
                                    or self._session.snapshot()!=expected):raise SessionPublicationDiscarded()
                            if not guard():raise SessionPublicationDenied()
                            self._owner=current_thread();self._sequence+=1
                            handle=StatePublication(message.sequence,self._sequence,revision,message.request_id,message.connection_id,expected,
                                version,cloud,cloud_transfer if version==2 else None)
                            self._requests.add(digest);self._issued=handle;self._token=cancellation;self._gate=gate;returned.append(handle)
                        if version==2:cloud_transfer(expected,cancellation,issue)
                        else:issue()
                    try:
                        if not self._session.commit_local_if_current(expected,cancellation,admit):raise SessionPublicationDiscarded()
                    except (SessionPublicationDiscarded,CloudTransferChanged):
                        # Do not throw through the gate: it intentionally redacts consumer exceptions.
                        current_authority();return None
                    return returned[0]
                try:handle=gate.with_message_access(message,cancellation,authorized)
                except Exception:
                    if cancellation.cancelled:
                        current_authority();gate.consume_cancelled(message,cancellation);raise SessionPublicationDiscarded()
                    raise
                if handle is None:raise SessionPublicationDiscarded()
                return handle
        except SessionPublicationDiscarded:raise
        except Exception:raise SessionPublicationDenied() from None
    def release(self,handle,cancellation):
        """Final bounded worker handoff, no network/UI work under these locks.

        A future transport must use request correlation + a local round-trip
        deadline; reception time alone cannot make a delayed snapshot fresh.
        """
        self._owned()
        with self._lock:
            self._owned()
            if (type(handle) is not StatePublication or handle is not self._issued
                    or type(cancellation) is not Cancellation or cancellation is not self._token):raise SessionPublicationDenied()
            gate=self._gate
            try:
                self._live();returned=[]
                def authorized(decision,guard):
                    def handoff():
                        self._live()
                        if (handle is not self._issued or handle.policy_revision!=self._revision
                                or not guard() or cancellation.cancelled):raise SessionPublicationDenied()
                        state=handle.expected
                        value=dict(protocol_version=1,type='session.state',connection_id=handle.connection_id,session_id=state.session_id,
                            request_id=handle.request_id,request_sequence=handle.request_sequence,
                            publication_sequence=handle.publication_sequence,policy_revision=handle.policy_revision,
                            config_revision=state.config_revision,context_revision=state.context_revision,epoch=state.epoch,
                            paused=state.paused,closed=state.closed,synthetic=self._synthetic)
                        original=json.dumps(value,separators=(',',':'),sort_keys=True,ensure_ascii=True).encode('utf-8')
                        def finish(cloud=None):
                            wire=original
                            if handle.state_version==2:
                                if (type(cloud) is not CloudTransferSnapshot or cloud!=handle.cloud
                                        or cloud.lifetime is not handle.cloud.lifetime or cloud.lifetime.cancelled):raise SessionPublicationDenied()
                                wire=encode_v2(original,cloud_transfer=cloud.value)
                            if len(wire)>self.MAX_BYTES or not guard() or cancellation.cancelled:raise SessionPublicationDenied()
                            self._drop();returned.append(wire)
                        if handle.state_version==2:
                            if handle.cloud.lifetime.cancelled:raise SessionPublicationDenied()
                            handle.cloud_reader(handle.expected,cancellation,finish)
                        else:finish()
                    if not self._session.commit_local_if_current(handle.expected,cancellation,handoff):raise SessionPublicationDenied()
                gate.with_current_access(DeviceScope.RESULTS,cancellation,authorized)
                return returned[0]
            except Exception:
                self._drop();raise SessionPublicationDenied() from None
    def discard(self,handle):
        self._owned()
        with self._lock:
            if type(handle) is not StatePublication or handle is not self._issued:raise SessionPublicationDenied()
            self._drop()
