"""Inert per-connection message recording; no command/audio/result execution.

Message kind maps to a server-side scope. Future transport must validate actual
TLS/identity/schema and never treat these metadata receipts as completed work.
"""
from dataclasses import dataclass,field
from enum import StrEnum
import hashlib
from threading import RLock

from .pairing import PairingRegistry,ConnectionLease,DeviceScope,PairingDenied
from ..domain.engines import identifier
from ..providers.contracts import Cancellation


class DeviceMessageDenied(ValueError):
    def __init__(self):super().__init__('device_message_not_recorded')


class DeviceMessageKind(StrEnum):
    CONTROL='control.command'
    AUDIO='audio.frame'
    RESULTS='results.subscribe'


KIND_SCOPE={DeviceMessageKind.CONTROL:DeviceScope.CONTROL,DeviceMessageKind.AUDIO:DeviceScope.AUDIO,DeviceMessageKind.RESULTS:DeviceScope.RESULTS}


@dataclass(frozen=True)
class DeviceMessage:
    connection_id:str=field(repr=False)
    session_id:str=field(repr=False)
    request_id:str=field(repr=False)
    sequence:int
    kind:DeviceMessageKind
    payload:bytes=field(repr=False)


@dataclass(frozen=True)
class RecordedMessage:
    sequence:int
    request_id:str=field(repr=False)
    scope:DeviceScope
    disposition:str='recorded_only'


@dataclass(frozen=True)
class _Receipt:
    signature:tuple=field(repr=False)
    acknowledgement:RecordedMessage


@dataclass(frozen=True)
class _State:
    last_sequence:int=0
    seen:frozenset[str]=field(default=frozenset(),repr=False)
    receipts:tuple[_Receipt,...]=field(default=(),repr=False)


class OfflineMessageGate:
    MAX_MESSAGES=4096
    MAX_CACHED_RECEIPTS=8
    MAX_PAYLOAD=65536

    def __init__(self,registry,connection,session_id,*,continuous_audio=False):
        if type(registry) is not PairingRegistry or type(connection) is not ConnectionLease or not identifier(session_id,64):raise DeviceMessageDenied()
        self._continuous=continuous_audio is True
        if self._continuous:self.MAX_MESSAGES=20000
        self._registry=registry;self._connection=connection;self._session_id=session_id
        self._lock=RLock();self._state=_State();self._closed=False;self._consumer_key=object()
        try:
            registry.bind_connection_consumer(connection,self._consumer_key)
        except Exception:raise DeviceMessageDenied() from None

    def record(self,message,cancellation):
        return self._record(message,cancellation,False)

    def consume_cancelled(self,message,cancellation):
        """Consume metadata only; never invoke an execution/publication consumer."""
        if type(cancellation) is not Cancellation or not cancellation.cancelled:raise DeviceMessageDenied()
        self._record(message,cancellation,True)

    def _record(self,message,cancellation,cancelled_metadata):
        if (type(message) is not DeviceMessage or type(cancellation) is not Cancellation
                or not identifier(message.connection_id,64) or not identifier(message.session_id,64)
                or not identifier(message.request_id,64) or type(message.sequence) is not int or not 1<=message.sequence<=2**63-1
                or type(message.kind) is not DeviceMessageKind or type(message.payload) is not bytes
                or len(message.payload)>self.MAX_PAYLOAD):raise DeviceMessageDenied()
        signature=(message.sequence,message.request_id,message.kind,hashlib.sha256(message.payload).digest())
        with self._lock:
            if self._closed or (not cancelled_metadata and cancellation.cancelled) or message.session_id!=self._session_id or message.connection_id!=self._connection.connection_id:
                raise DeviceMessageDenied()
            def consume(decision,guard):
                if not guard() or (not cancelled_metadata and cancellation.cancelled):raise DeviceMessageDenied()
                state=self._state
                for receipt in state.receipts:
                    if receipt.signature==signature:
                        if not guard() or (not cancelled_metadata and cancellation.cancelled):raise DeviceMessageDenied()
                        return receipt.acknowledgement
                if (message.sequence!=state.last_sequence+1 or message.request_id in state.seen or state.last_sequence>=self.MAX_MESSAGES and (not self._continuous or message.kind is not DeviceMessageKind.CONTROL)):
                    raise DeviceMessageDenied()
                ack=RecordedMessage(message.sequence,message.request_id,decision.scope)
                receipts=(state.receipts+(_Receipt(signature,ack),))[-self.MAX_CACHED_RECEIPTS:]
                seen=frozenset(r.signature[1] for r in receipts) if self._continuous else state.seen|{message.request_id}
                staged=_State(message.sequence,seen,receipts)
                if not guard() or (not cancelled_metadata and cancellation.cancelled):raise DeviceMessageDenied()
                self._state=staged
                return ack
            try:return self._registry.with_connection_access(self._connection,KIND_SCOPE[message.kind],consume,consumer_key=self._consumer_key)
            except Exception:raise DeviceMessageDenied() from None

    def metadata(self):
        with self._lock:
            return dict(recorded_count=self._state.last_sequence,last_sequence=self._state.last_sequence,cached_receipts=len(self._state.receipts),closed=self._closed)

    def with_message_access(self,message,cancellation,consumer):
        """Recheck after metadata recording; trusted bounded local consumer only.

        Recording may remain if later permission/execution fails. The returned
        RecordedMessage is never itself an execution permit.
        """
        if not callable(consumer):raise DeviceMessageDenied()
        with self._lock:
            ack=self.record(message,cancellation)
            return self.with_current_access(ack.scope,cancellation,lambda decision,guard:consumer(ack,decision,guard))

    def with_current_access(self,scope,cancellation,consumer):
        """Current permission fence for trusted local work; no metadata ACK.

        Consumers must recheck guard immediately before a bounded mutation or
        returning private data. Never expose this callback API to wire input.
        """
        if type(scope) is not DeviceScope or type(cancellation) is not Cancellation or not callable(consumer):raise DeviceMessageDenied()
        with self._lock:
            if self._closed:raise DeviceMessageDenied()
            def consume(decision,registry_guard):
                def guard():return not self._closed and not cancellation.cancelled and registry_guard()
                if not guard():raise DeviceMessageDenied()
                return consumer(decision,guard)
            try:return self._registry.with_connection_access(self._connection,scope,consume,consumer_key=self._consumer_key)
            except Exception:raise DeviceMessageDenied() from None

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed=True;self._state=_State()
                try:self._registry.close_connection(self._connection,consumer_key=self._consumer_key)
                except PairingDenied:pass
