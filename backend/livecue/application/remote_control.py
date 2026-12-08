"""Worker-only offline control dispatch into a bound simulated EngineSession.

No WSS, provider, microphone, storage or result subscription execution. Message
data only chooses a whitelisted simulation control, never a callable/approval.
"""
from dataclasses import replace
import hashlib

from .engine_session import EngineSession
from ..security.pairing import PairingRegistry
from ..security.device_messages import OfflineMessageGate,DeviceMessageKind
from ..security.device_json import decode_device_json
from ..providers.contracts import Cancellation


class RemoteDispatchDenied(ValueError):
    def __init__(self):super().__init__('remote_control_not_dispatched')


class OfflineControlDispatcher:
    def __init__(self,session,registry):
        if type(session) is not EngineSession or type(registry) is not PairingRegistry:raise RemoteDispatchDenied()
        self._session=session;self._registry=registry;self._session_id=session.snapshot().session_id

    def dispatch(self,gate,wire,cancellation):
        if (type(gate) is not OfflineMessageGate or gate._registry is not self._registry or gate._session_id!=self._session_id
                or type(cancellation) is not Cancellation):raise RemoteDispatchDenied()
        try:
            frame=decode_device_json(wire);message=frame.message;control=frame.control
            if message.kind is not DeviceMessageKind.CONTROL or control is None or message.session_id!=self._session_id:
                raise RemoteDispatchDenied()
            # Excludes connection ID/sequence so an intentional authenticated
            # reconnect retry shares the bound session's previous outcome.
            digest=hashlib.sha256(self._session_id.encode('ascii')+b'\0'+message.payload).hexdigest()
            def consume(ack,decision,guard):
                current=self._session.snapshot();declared=control.expected
                expected=replace(current,config_revision=declared.config_revision,context_revision=declared.context_revision,epoch=declared.epoch)
                return self._session.apply_remote_control(message.request_id,digest,control.action,expected=expected,
                    settings=control.settings,cancellation=cancellation,before_commit=guard)
            return gate.with_message_access(message,cancellation,consume)
        except Exception:raise RemoteDispatchDenied() from None
