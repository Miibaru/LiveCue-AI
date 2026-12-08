"""Bounded worker for one preauthenticated logical connection; no socket IO.

Cold composition supplies the real owned message gate and dispatcher. start()
transfers gate cleanup to this worker. A metadata receipt is only queue admission.
"""
from collections import deque
from dataclasses import dataclass, field
from threading import Event, Lock, Thread, current_thread
import math
import time

from .remote_control import OfflineControlDispatcher, RemoteDispatchDenied
from .engine_session import SessionControl, RemoteControlResult
from .synthetic_session_publication import SyntheticSessionStatePublisher,SessionPublicationDenied,SessionPublicationDiscarded
from .synthetic_review_publication import SyntheticReviewPublisher,ReviewPublicationDenied
from .session_state_v2 import SessionStateVersion
from ..security.device_messages import OfflineMessageGate, DeviceMessageKind
from ..security.device_json import decode_device_json,ResultTopic
from ..security.pairing import DeviceScope
from ..providers.contracts import Cancellation


class APIControlDenied(ValueError):
    def __init__(self):super().__init__('api_control_unavailable')


@dataclass(frozen=True)
class APIControlTicket:
    sequence:int


@dataclass(frozen=True)
class APIControlOutcome:
    ticket:APIControlTicket
    status:str
    code:str
    terminal:bool=False


@dataclass(frozen=True)
class APIStateDelivery:
    ticket:APIControlTicket
    wire:bytes=field(repr=False)


@dataclass(frozen=True)
class APIReviewDelivery:
    ticket:APIControlTicket
    wire:bytes=field(repr=False)


@dataclass(frozen=True)
class _Request:
    ticket:APIControlTicket
    kind:str
    cancellation:Cancellation=field(repr=False)
    wire:bytes|None=field(default=None,repr=False)
    stop:bool=False


class APIControlWorker:
    MAX_PENDING=8
    MAX_RECORDS=16
    TIMEOUT=3.0

    def __init__(self,dispatcher,gate,*,publication=None,review_publication=None,mobile_pipeline=None,
                 session_state_v2=False,cloud_transfer=None):
        if (type(dispatcher) is not OfflineControlDispatcher or type(gate) is not OfflineMessageGate
                or gate._registry is not dispatcher._registry or gate._session_id!=dispatcher._session_id
                or publication is not None and (type(publication) is not SyntheticSessionStatePublisher
                    or publication._session is not dispatcher._session or publication._registry is not dispatcher._registry)
                or type(session_state_v2) is not bool or session_state_v2 and (publication is None or not callable(cloud_transfer))
                or review_publication is not None and (type(review_publication) is not SyntheticReviewPublisher
                    or review_publication._session is not dispatcher._session or review_publication._registry is not dispatcher._registry)):
            raise APIControlDenied()
        self._dispatcher=dispatcher;self._gate=gate;self._capability=object()
        self._state_negotiation=SessionStateVersion(gate._connection.connection_id,gate._session_id) if session_state_v2 else None
        self._cloud_transfer=cloud_transfer if session_state_v2 else None
        if mobile_pipeline is not None:
            from .mobile_probe_pipeline import MobileProbePipeline
            from .mobile_local_pipeline import MobileLocalPipeline
            if type(mobile_pipeline) not in (MobileProbePipeline,MobileLocalPipeline) or mobile_pipeline.session is not dispatcher._session:raise APIControlDenied()
            if type(mobile_pipeline) is MobileLocalPipeline:self.TIMEOUT=15.0
        self._mobile_pipeline=mobile_pipeline
        self._lock=Lock();self._wake=Event();self._done=Event();self._thread=None
        self._started=False;self._accepting=False;self._closing=False;self._failed=False
        self._cleanup=None;self._claimed=False;self._sequence=0
        self._permission_lost=False
        self._authorized=False
        self._pending=deque();self._stop_request=None;self._active=None
        self._slots={};self._outcomes=deque();self._stop_sequence=None
        self._streaming=review_publication is not None and not review_publication._synthetic
        self._subscription_ticket=None
        self._review_publication=review_publication;self._review_ticket=None;self._review=None;self._review_token=None
        self._review_wire=None;self._review_revision=None;self._review_topic=None;self._review_requested=False;self._review_done=False
        self._review_failed=False;self._review_used=False;self._review_policy_revision=None;self._review_policy_topic=None
        self._publication=publication;self._state_ticket=None;self._state=None;self._state_token=None
        self._state_wire=None;self._state_revision=None;self._state_requested=False;self._state_done=False;self._state_failed=False;self._state_used=False;self._state_policy_revision=None
        self._state_cloud=None

    @property
    def capability(self):
        """Server-only ASGI handoff object; never serialize into headers/wire."""
        return self._capability

    def state_v2_advertisement_ready(self):
        with self._lock:
            return self._state_negotiation is not None and self._authorized and not self._closing and self._stop_sequence is None

    def claim_transport(self,capability):
        with self._lock:
            if capability is not self._capability or not self._accepting or self._claimed:
                raise APIControlDenied()
            self._claimed=True

    def start(self):
        with self._lock:
            if self._started or self._closing:raise APIControlDenied()
            self._started=True;self._accepting=True;self._cleanup=False
            self._thread=Thread(target=self._run,name='LiveCueAPIControl',daemon=True)
            try:self._thread.start()
            except Exception:
                self._accepting=False;self._closing=True;self._failed=True;self._done.set()
                raise APIControlDenied() from None

    def _submit(self,kind,wire=None,stop=False):
        with self._lock:
            ordinary=len(self._slots)-(self._stop_sequence is not None)
            if (not self._accepting or self._done.is_set() or self._sequence>=2**63-1
                    or kind=='state' and self._state_ticket is not None
                    or kind=='review' and (self._review_ticket is not None or self._subscription_ticket is not None)
                    or stop and self._stop_sequence is not None
                    or not stop and (self._stop_sequence is not None or len(self._pending)>=self.MAX_PENDING or ordinary>=self.MAX_RECORDS)):
                raise APIControlDenied()
            self._sequence+=1;ticket=APIControlTicket(self._sequence)
            request=_Request(ticket,kind,Cancellation(time.monotonic()+self.TIMEOUT,time.monotonic),wire,stop)
            self._slots[ticket.sequence]=ticket
            if kind=='state':self._state_ticket=ticket
            if kind=='review':self._review_ticket=ticket
            if stop:
                if self._state_negotiation is not None:self._state_negotiation.close()
                self._stop_request=request;self._stop_sequence=ticket.sequence;self._clear_state_locked();self._clear_review_locked()
            else:self._pending.append(request)
            self._wake.set();return ticket

    def authorize(self):return self._submit('authorize')

    def submit(self,wire):
        # Bounded protocol validation only, never session/gate/backend access on
        # the caller/event-loop thread. Worker redecodes immutable bytes later.
        try:
            if self._mobile_pipeline is not None and type(wire) is bytes and wire.startswith(b'LCUA'):
                from ..security.device_audio import decode_device_audio
                decode_device_audio(wire)
                return self._submit('audio',wire)
            decoded=decode_device_json(wire)
            if (decoded.message.kind is DeviceMessageKind.RESULTS and decoded.subscription is not None
                    and decoded.subscription.topics==(ResultTopic.SESSION,) and self._publication is not None):
                return self._submit('state',wire)
            if (decoded.message.kind is DeviceMessageKind.RESULTS and decoded.subscription is not None
                    and len(decoded.subscription.topics)==1 and decoded.subscription.topics[0] in SyntheticReviewPublisher.BODY_TOPICS
                    and self._review_publication is not None):
                return self._submit('review',wire)
            if decoded.message.kind is not DeviceMessageKind.CONTROL or decoded.control is None:
                raise APIControlDenied()
            return self._submit('control',wire,decoded.control.action is SessionControl.STOP)
        except Exception:raise APIControlDenied() from None

    def _clear_state_locked(self):
        if self._state_token is not None:self._state_token.cancel()
        self._state_ticket=None;self._state=None;self._state_token=None;self._state_wire=None
        self._state_revision=None;self._state_requested=False;self._state_done=False
        self._state_cloud=None

    def request_state_delivery(self):
        """Metadata request; only the owned worker rechecks current authority."""
        with self._lock:
            if self._closing or self._state_failed or self._state is None or self._state_requested:return False
            self._state_requested=True;self._wake.set();return True

    def take_state_delivery(self):
        """Final transport-slot consumption: metadata/local policy only, no backend.

        Called inside the transport's send lock immediately before native send.
        Authority was checked at worker handoff; already released bytes cannot
        be unsent by later registry changes. STOP/close/local policy clear this slot.
        """
        with self._lock:
            if not self._state_done:return None
            if (self._closing or self._stop_sequence is not None or self._state_token is None
                    or self._state_token.cancelled or self._state_cloud is not None and self._state_cloud.lifetime.cancelled
                    or not self._publication.policy_current(self._state_revision)):
                self._state_failed=True;self._closing=True;self._accepting=False;self._clear_state_locked();self._wake.set();return None
            result=APIStateDelivery(self._state_ticket,self._state_wire);self._clear_state_locked();return result

    def _deliver_state(self):
        with self._lock:
            if not self._state_requested or self._state is None:return
            # The owned worker already released/froze bytes before completed.
            # A later context change cannot turn this snapshot into a fatal error.
            self._state_requested=False
            if self._closing or self._stop_sequence is not None or self._state_token.cancelled:
                self._clear_state_locked();return
            self._state=None;self._state_done=True

    def _clear_review_locked(self):
        if self._review_token is not None:self._review_token.cancel()
        self._review_ticket=None;self._review=None;self._review_token=None;self._review_wire=None
        self._review_revision=None;self._review_topic=None;self._review_requested=False;self._review_done=False

    def request_review_delivery(self):
        """Metadata only. ASGI holds send_lock before requesting final handoff."""
        with self._lock:
            if self._closing or self._review_failed or self._review is None or self._review_requested:return False
            self._review_requested=True;self._wake.set();return True

    def take_review_delivery(self):
        """Consume one bounded transport slot; no workflow/registry read on loop.

        The worker's release is the source/authority linearization point. Caller
        must already hold its send lock; later changes cannot unsend these bytes.
        """
        with self._lock:
            if not self._review_done:return None
            if (self._closing or self._stop_sequence is not None or self._review_token is None
                    or self._review_token.cancelled
                    or not self._review_publication.policy_current(self._review_revision,self._review_topic)):
                self._review_failed=True;self._closing=True;self._accepting=False;self._clear_review_locked();self._wake.set();return None
            result=APIReviewDelivery(self._review_ticket,self._review_wire);self._clear_review_locked();return result

    def _prepare_review_push(self):
        if not self._streaming:return
        with self._lock:
            if self._subscription_ticket is None or self._review_ticket is not None or self._closing or self._stop_sequence is not None:return
        token=Cancellation(time.monotonic()+3,time.monotonic)
        def permission():
            return self._gate.with_current_access(DeviceScope.RESULTS,Cancellation(time.monotonic()+.1,time.monotonic),lambda d,g:g())
        try:
            if not permission():raise ValueError('results_permission_lost')
        except Exception:
            with self._lock:self._permission_lost=True;self._closing=True;self._accepting=False
            return
        try:handle=self._review_publication.prepare_push(token)
        except Exception:
            # A policy/encoder/timeout failure must not invalidate a valid token.
            lost=False
            try:lost=not permission()
            except Exception:lost=True
            with self._lock:
                self._permission_lost=lost;self._review_failed=not lost;self._closing=True;self._accepting=False
            return
        if handle is None:return
        with self._lock:
            if self._closing or self._stop_sequence is not None:token.cancel();return
            self._review_ticket=self._subscription_ticket;self._review=handle;self._review_token=token
            self._review_revision=handle.policy_revision;self._review_topic=handle.topic

    def _deliver_review(self):
        with self._lock:
            if not self._review_requested or self._review is None:return
            handle=self._review;token=self._review_token;self._review_requested=False
        try:wire=self._review_publication.release(handle,token)
        except ReviewPublicationDenied:
            with self._lock:
                if self._closing or self._stop_sequence is not None:
                    self._clear_review_locked();return
                if self._streaming and self._dispatcher._session.snapshot()!=handle.expected:
                    self._clear_review_locked();return
                self._review_failed=True;self._closing=True;self._accepting=False;self._clear_review_locked();self._discard_pending_locked()
            return
        with self._lock:
            if self._closing or self._stop_sequence is not None or token.cancelled:self._clear_review_locked();return
            self._review=None;self._review_wire=wire;self._review_done=True

    def _finish_locked(self,request,status,code,terminal=False):
        self._outcomes.append(APIControlOutcome(request.ticket,status,code,terminal))

    def _discard_pending_locked(self):
        requests=list(self._pending);self._pending.clear()
        if self._stop_request is not None:requests.append(self._stop_request);self._stop_request=None
        for request in requests:
            request.cancellation.cancel()
            self._finish_locked(request,'discarded','api_request_discarded')

    def access_current(self,scope=DeviceScope.CONTROL):
        try:
            valid=self._gate._registry.connection_result_current(self._gate._connection,scope) is True
        except Exception:valid=False
        if not valid:
            with self._lock:self._permission_lost=True
            self.close()
        return valid

    def close(self):
        """Nonblocking cancellation; wait_stopped separately confirms cleanup.

        Before start the caller still owns its gate; no worker resource exists.
        Closing a connection does not claim the shared EngineSession was stopped.
        """
        with self._lock:
            if self._state_negotiation is not None:self._state_negotiation.close()
            self._accepting=False;self._closing=True;self._clear_state_locked();self._clear_review_locked()
            self._discard_pending_locked()
            if self._active is not None:self._active.cancellation.cancel()
            if not self._started:self._cleanup=True;self._done.set()
            self._wake.set()
        if self._publication is not None:self._publication.close()
        if self._review_publication is not None:self._review_publication.close()

    def take(self,ticket):
        with self._lock:
            if type(ticket) is not APIControlTicket or self._slots.get(ticket.sequence) is not ticket:
                raise APIControlDenied()
            for outcome in self._outcomes:
                if outcome.ticket is ticket:
                    self._outcomes.remove(outcome);self._release_locked(outcome);return outcome
            return None

    def _release_locked(self,outcome):
        self._slots.pop(outcome.ticket.sequence,None)
        if self._stop_sequence==outcome.ticket.sequence:self._stop_sequence=None

    def drain_results(self):
        with self._lock:
            results=tuple(self._outcomes);self._outcomes.clear()
            for outcome in results:self._release_locked(outcome)
            return results

    def metadata(self):
        with self._lock:
            return dict(started=self._started,accepting=self._accepting,closing=self._closing,
                running=self._thread is not None and self._thread.is_alive(),exited=self._done.is_set(),
                failed=self._failed,cleanup_confirmed=self._cleanup,pending=len(self._pending),
                permission_lost=self._permission_lost,
                stop_pending=self._stop_request is not None,active=self._active is not None,
                records=len(self._slots),outcomes=len(self._outcomes),
                state_pending=self._state_ticket is not None,state_ready=self._state_done,state_failed=self._state_failed,
                review_pending=self._review_ticket is not None,review_ready=self._review_done,review_failed=self._review_failed)

    def wait_stopped(self,timeout=3.0):
        if (type(timeout) not in (float,int) or not math.isfinite(timeout) or not 0<=timeout<=3
                or current_thread() is self._thread):raise APIControlDenied()
        thread=self._thread
        if thread is None:return self._done.is_set()
        thread.join(timeout)
        return not thread.is_alive()

    def _run(self):
        try:
            while True:
                with self._lock:
                    if self._closing:break
                try:
                    token=Cancellation(time.monotonic()+self.TIMEOUT,time.monotonic)
                    if self._gate.with_current_access(DeviceScope.CONTROL,token,lambda d,g:g()) is not True:
                        raise APIControlDenied()
                except Exception:
                    with self._lock:
                        self._permission_lost=True;self._closing=True;self._accepting=False
                        self._clear_state_locked();self._clear_review_locked();self._discard_pending_locked()
                    break
                with self._lock:
                    check_state_policy=self._state_used and self._stop_sequence is None
                    state_policy_revision=self._state_policy_revision
                if check_state_policy and not self._publication.policy_current(state_policy_revision):
                    with self._lock:
                        if not self._closing:self._state_failed=True
                        self._closing=True;self._accepting=False;self._clear_state_locked();self._discard_pending_locked()
                    break
                with self._lock:
                    check_review_policy=self._review_used and self._stop_sequence is None
                    review_revision=self._review_policy_revision;review_topic=self._review_policy_topic
                if check_review_policy and not self._review_publication.policy_current(review_revision,review_topic):
                    with self._lock:
                        if not self._closing:self._review_failed=True
                        self._closing=True;self._accepting=False;self._clear_review_locked();self._clear_state_locked();self._discard_pending_locked()
                    break
                self._prepare_review_push();self._deliver_state();self._deliver_review()
                with self._lock:
                    self._wake.clear()
                    if self._closing:break
                    # Authenticate wire sequences in arrival order. STOP has a
                    # reserved admission slot; it cannot skip signed/replay state
                    # for earlier controls, and blocks further ordinary admission.
                    request=self._pending.popleft() if self._pending else self._stop_request
                    if request is self._stop_request:self._stop_request=None
                    self._active=request
                if request is None:
                    self._wake.wait(.1);continue
                terminal=False
                try:
                    if (self._state_negotiation is not None and self._state_negotiation.state=='UNDECIDED'
                            and request.kind not in ('state','authorize') and not request.cancellation.cancelled):
                        # Record/authorize the first non-state frame through the
                        # same gate; its consumer repeats the exact cached receipt.
                        # Never select from caller-thread queue admission.
                        if request.kind=='audio':
                            from ..security.device_audio import decode_device_audio
                            message=decode_device_audio(request.wire).message
                        else:message=decode_device_json(request.wire).message
                        def choose(ack,decision,guard):
                            if not guard() or request.cancellation.cancelled:raise ValueError('api_request_discarded')
                            self._state_negotiation.choose(message,None)
                        self._gate.with_message_access(message,request.cancellation,choose)
                    if request.cancellation.cancelled and request.kind!='state':
                        status,code='discarded','api_request_discarded'
                        if request.kind=='review':
                            with self._lock:self._review_failed=True;self._closing=True;self._accepting=False;self._clear_review_locked()
                    elif request.kind=='review' and self._streaming:
                        revision,topic=self._review_publication.subscribe(self._gate,request.wire,request.cancellation)
                        with self._lock:
                            self._subscription_ticket=request.ticket;self._review_ticket=None
                            self._review_used=True;self._review_policy_revision=revision;self._review_policy_topic=topic
                        status,code='completed','api_control_completed'
                    elif request.kind=='review':
                        handle=self._review_publication.prepare_latest(self._gate,request.wire,request.cancellation)
                        with self._lock:
                            discard=self._closing or self._stop_sequence is not None
                            if not discard:
                                self._review=handle;self._review_token=request.cancellation;self._review_revision=handle.policy_revision;self._review_topic=handle.topic
                                self._review_used=True;self._review_policy_revision=handle.policy_revision;self._review_policy_topic=handle.topic
                        if discard:
                            self._review_publication.discard(handle);status,code='discarded','api_request_discarded'
                        else:status,code='completed','api_control_completed'
                    elif request.kind=='state':
                        if self._state_negotiation is None:handle=self._publication.prepare(self._gate,request.wire,request.cancellation)
                        else:handle=self._publication.prepare(self._gate,request.wire,request.cancellation,
                            negotiation=self._state_negotiation,cloud_transfer=self._cloud_transfer)
                        with self._lock:
                            discard=self._closing or self._stop_sequence is not None
                            if not discard:
                                self._state=handle;self._state_token=request.cancellation;self._state_revision=handle.policy_revision
                                self._state_cloud=handle.cloud
                                self._state_used=True;self._state_policy_revision=handle.policy_revision
                        if discard:
                            self._publication.discard(handle);status,code='discarded','api_request_discarded'
                        else:
                            try:wire=self._publication.release(handle,request.cancellation)
                            except SessionPublicationDenied:
                                # A prepare/release context race consumes only this
                                # sync request. Subsequent control/STOP stays usable.
                                with self._lock:self._clear_state_locked()
                                status,code='discarded','api_request_discarded'
                            else:
                                with self._lock:
                                    discard=self._closing or self._stop_sequence is not None or request.cancellation.cancelled
                                    if discard:self._clear_state_locked()
                                    else:self._state_wire=wire
                                status,code=('discarded','api_request_discarded') if discard else ('completed','api_control_completed')
                    elif request.kind=='audio':
                        self._mobile_pipeline.push(self._gate,request.wire,request.cancellation)
                        status,code='completed','api_audio_completed'
                    elif request.kind=='authorize':
                        authorized=self._gate.with_current_access(DeviceScope.CONTROL,request.cancellation,lambda d,g:g())
                        with self._lock:self._authorized=authorized is True
                        status,code=('authorized','api_connection_authorized') if authorized else ('denied','api_request_denied')
                    else:
                        result=self._dispatcher.dispatch(self._gate,request.wire,request.cancellation)
                        if self._mobile_pipeline is not None:self._mobile_pipeline.after_control()
                        if type(result) is not RemoteControlResult or result.status not in ('completed','rejected','discarded','unconfirmed'):
                            raise ValueError('Unexpected dispatcher result')
                        status=result.status;code='api_control_'+status
                        terminal=request.stop and status=='completed' and result.snapshot is not None and result.snapshot.closed
                except ReviewPublicationDenied:
                    status,code='denied','api_request_denied'
                    with self._lock:self._review_failed=True;self._closing=True;self._accepting=False;self._clear_review_locked()
                except SessionPublicationDiscarded:
                    # A prepare race or authenticated exact replay consumes only this SYNC.
                    status,code='discarded','api_request_discarded'
                    with self._lock:self._clear_state_locked()
                except SessionPublicationDenied:
                    status,code='denied','api_request_denied'
                    with self._lock:self._state_failed=True;self._closing=True;self._accepting=False;self._clear_state_locked()
                except (RemoteDispatchDenied,ValueError):status,code='denied','api_request_denied'
                except BaseException:
                    status,code='error','api_worker_failed'
                    with self._lock:self._failed=True;self._closing=True;self._accepting=False
                with self._lock:
                    self._active=None;self._finish_locked(request,status,code,terminal)
                    if terminal:self._closing=True;self._accepting=False
                    if self._closing:self._discard_pending_locked()
        except BaseException:
            with self._lock:
                self._failed=True;self._closing=True;self._accepting=False
                if self._active is not None:
                    self._finish_locked(self._active,'error','api_worker_failed');self._active=None
                self._discard_pending_locked()
        finally:
            if self._state_negotiation is not None:self._state_negotiation.close()
            if self._mobile_pipeline is not None:
                if hasattr(self._mobile_pipeline,'connection_closed'):self._mobile_pipeline.connection_closed(self._gate)
                else:self._mobile_pipeline.link.source.stop()
            if self._publication is not None:self._publication.close()
            if self._review_publication is not None:self._review_publication.close()
            with self._lock:self._clear_state_locked();self._clear_review_locked()
            try:
                self._gate.close()
                with self._lock:self._cleanup=True
            except BaseException:
                with self._lock:self._failed=True;self._cleanup=False
            with self._lock:self._accepting=False
            self._done.set()
