"""Explicit synthetic PCM -> owned STT -> one-shot confirmed workflow handoff.

No capture, file/network IO, SDK activation, implicit resume or generation. This
bridge owns only one pending private event. UI/wire provenance is a later stage.
"""
import asyncio
import math
import time
from dataclasses import dataclass,field
from threading import Event,Lock,RLock,current_thread,main_thread
from uuid import uuid4

from .engine_session import EngineSession,Snapshot
from .material_presentation import MaterialPresentation
from ..domain.engines import STTEngine,identifier
from ..providers.contracts import (AudioSegment,Identity,Cancellation,STTReply,STTNoSpeech,
    TranscriptEvent,valid_stt_reply)
from ..providers.persistent_session_stt import PersistentSessionSTTProvider
from ..workers.stt_protocol import STTProcessRequest,encode_request,decode_request


class STTHandoffDenied(ValueError):
    def __init__(self):super().__init__('synthetic_stt_handoff_unavailable')


@dataclass(frozen=True,repr=False)
class STTHandoffTicket:
    nonce:str
    identity:Identity=field(repr=False)
    disposition:str


@dataclass(frozen=True)
class STTHandoffReceipt:
    snapshot:Snapshot=field(repr=False)
    segment_id:str
    disposition:str
    evicted_segment_ids:tuple=()
    origin:str='simulated_stt'


class SyntheticSTTWorkflow:
    _LOCAL=False;_ORIGIN='simulated_stt';_ORIGIN_ATTR='_stt_speech'
    MAX_ISSUED=4096
    HANDOFF_SECONDS=5

    def __init__(self,workflow,provider,*,synthetic_confirmed=False,clock=time.monotonic):
        if (synthetic_confirmed is not True or not callable(clock) or type(workflow) is not MaterialPresentation
                or type(provider) is not PersistentSessionSTTProvider
                or provider._session is not workflow._session
                or workflow._session._registry.resolve('stt',STTEngine.OPENVINO_WHISPER) is not provider):
            raise STTHandoffDenied()
        self._flow=workflow;self._session=workflow._session;self._provider=provider
        self._lock=RLock();self._call=Lock();self._pending=None;self._active=None;self._closed=Event();self._issued=0
        self._clock=clock;self._last_clock=None

    def _capture(self,identity,segment,settings):
        return decode_request(encode_request(STTProcessRequest(identity,segment,settings,'a'*32,1,5000)))

    @staticmethod
    def _worker():
        if current_thread() is main_thread():raise STTHandoffDenied()
        try:asyncio.get_running_loop()
        except RuntimeError:return
        raise STTHandoffDenied()

    def _now(self):
        value=self._clock()
        if (type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=1e12
                or self._last_clock is not None and value<self._last_clock):raise STTHandoffDenied()
        self._last_clock=value;return value

    def close(self):
        """Signal only; never wait for a workflow/session lock on the UI caller."""
        self._closed.set();self._provider.close()
        if self._lock.acquire(blocking=False):
            try:self._pending=None
            finally:self._lock.release()

    def begin(self,request_id,segment,expected,*,user_confirmed=False):
        self._worker()
        if (user_confirmed is not True or type(expected) is not Snapshot
                or type(segment) is not AudioSegment or not identifier(request_id,64)
                or not self._call.acquire(blocking=False)):raise STTHandoffDenied()
        try:
            with self._lock:
                if self._closed.is_set() or self._pending is not None or self._issued>=self.MAX_ISSUED:raise STTHandoffDenied()
                if expected!=self._session.snapshot() or expected.paused or expected.closed:raise STTHandoffDenied()
                identity=Identity(expected.session_id,expected.config_revision,expected.context_revision,expected.epoch,request_id)
                captured=self._capture(identity,segment,expected.settings.stt)
                deadline=self._now()+self.HANDOFF_SECONDS
                self._active=request_id;self._issued+=1
            result=self._session.transcribe(request_id,captured.segment,snapshot=expected)
            if (result.status not in ('completed','no_speech') or result.identity!=identity
                    or not valid_stt_reply(result.output,expected.settings.stt,captured.segment,self._provider.capabilities,local=self._LOCAL)
                    or not self._session.is_current(identity)):raise STTHandoffDenied()
            if type(result.output) is STTNoSpeech:
                event=None;kind='no_speech'
            elif type(result.output) is STTReply and len(result.output.events)==1:
                original=result.output.events[0]
                event=TranscriptEvent(original.segment_id,original.revision,original.text,original.is_final,
                    original.start_sample,original.end_sample,original.confidence);kind='confirmed'
            else:raise STTHandoffDenied()
            ticket=STTHandoffTicket(uuid4().hex,identity,kind)
            with self._lock:
                if self._closed.is_set() or self._now()>=deadline or not self._session.is_current(identity):raise STTHandoffDenied()
                issued=Identity(identity.session_id,identity.config_revision,identity.context_revision,identity.epoch,identity.request_id)
                self._pending=(ticket,event,captured.segment.segment_id,issued,ticket.nonce,kind,deadline)
            return ticket
        except Exception:raise STTHandoffDenied() from None
        finally:
            with self._lock:
                self._active=None
                if self._closed.is_set():self._pending=None
            self._call.release()

    def consume(self,ticket,cancellation):
        self._worker()
        if type(cancellation) is not Cancellation or not self._call.acquire(blocking=False):raise STTHandoffDenied()
        try:
            with self._lock:
                if self._closed.is_set() or self._pending is None or type(ticket) is not STTHandoffTicket or self._pending[0] is not ticket:raise STTHandoffDenied()
                _,event,segment_id,issued,nonce,kind,deadline=self._pending;self._pending=None
                if (type(ticket.nonce) is not str or ticket.nonce!=nonce or type(ticket.identity) is not Identity
                        or ticket.identity!=issued or type(ticket.disposition) is not str or ticket.disposition!=kind
                        or self._now()>=deadline):raise STTHandoffDenied()
                flow=self._flow
                with flow._lock:
                    flow._ready()
                    if event is None:
                        accepted=[]
                        def accept_silence():
                            if self._closed.is_set() or cancellation.cancelled or self._now()>=deadline:raise STTHandoffDenied()
                            accepted.append(self._session.snapshot())
                        if not self._session.commit_if_current(issued,cancellation,accept_silence):raise STTHandoffDenied()
                        return STTHandoffReceipt(accepted[0],segment_id,'no_speech',origin=self._ORIGIN)
                    if event.segment_id in flow._speech:raise STTHandoffDenied()
                    speech=dict(flow._speech);origins=dict(getattr(flow,self._ORIGIN_ATTR));evicted=()
                    if len(speech)>=flow.MAX_TRANSCRIPTS:
                        victim=(next(iter(speech)) if getattr(flow,'local_context',False)
                            else next((key for key,value in speech.items() if origins.get(key) is value),None))
                        if victim is None:raise STTHandoffDenied()
                        del speech[victim];origins.pop(victim,None);evicted=(victim,)
                    speech[event.segment_id]=event;origins[event.segment_id]=event
                    def commit():
                        if self._closed.is_set() or cancellation.cancelled or self._now()>=deadline:raise STTHandoffDenied()
                        try:
                            flow._speech=speech;setattr(flow,self._ORIGIN_ATTR,origins)
                            for victim in evicted:flow._forget_transcript_origins(victim)
                            flow._tickets.clear();flow._used.clear();flow._drafts.clear()
                        except Exception:
                            flow._failed=True;raise
                    committed=self._session._commit_confirmed_stt_context(issued,cancellation,commit)
                    if not committed:raise STTHandoffDenied()
                    return STTHandoffReceipt(committed,segment_id,'confirmed',evicted,self._ORIGIN)
        except Exception:raise STTHandoffDenied() from None
        finally:
            with self._lock:
                if self._closed.is_set():self._pending=None
            self._call.release()
