"""Worker-only synthetic body handoff, disabled until a separate local opt-in.

Lock order: publisher -> message gate -> registry -> workflow -> session.
Metadata subscriptions, projected copies and wire cards grant no body permission.
Only the original owned draft is reprojected under its workflow lock. Parsing
and encoding finish before the final session fence; no network/UI/model callback
runs here. Returned bytes have been handed off and cannot later be unsent.
"""
import asyncio
from dataclasses import dataclass,field
import hashlib
import json
import math
from threading import RLock,current_thread,main_thread
import time

from .engine_session import EngineSession,Snapshot
from .material_presentation import MaterialPresentation
from .experience_interview import ExperienceInterview
from .presentation_cards import PresentationCardProjector
from .interview_cards import InterviewCardProjector
from .presentation_cards import PresentationQuestionCard
from .interview_cards import InterviewDirectionCard
from .review_card_wire import encode_review_card,decode_review_card
from ..providers.contracts import Cancellation
from ..security.device_json import decode_device_json,ResultTopic
from ..security.device_messages import OfflineMessageGate,DeviceMessageKind
from ..security.pairing import PairingRegistry,DeviceScope


class ReviewPublicationDenied(ValueError):
    def __init__(self):super().__init__('synthetic_review_publication_unavailable')


@dataclass(frozen=True)
class ReviewPublication:
    request_sequence:int
    publication_sequence:int
    policy_revision:int
    topic:ResultTopic
    request_id:str=field(repr=False)
    connection_id:str=field(repr=False)
    expected:Snapshot=field(repr=False)
    deadline:float=field(repr=False)


class SyntheticReviewPublisher:
    MAX_REQUESTS=4096
    MAX_BYTES=65536
    HANDOFF_SECONDS=3
    BODY_TOPICS=frozenset({ResultTopic.QUESTION,ResultTopic.INTERVIEW})

    def __init__(self,presentation,interview,registry,*,synthetic_mode=False,local_mode=False,clock=time.monotonic):
        if ((synthetic_mode is True)==(local_mode is True) or type(presentation) is not MaterialPresentation
                or type(interview) is not ExperienceInterview or type(registry) is not PairingRegistry
                or presentation._session is not interview._session or type(presentation._session) is not EngineSession
                or not callable(clock)):raise ReviewPublicationDenied()
        self._synthetic=synthetic_mode is True
        self._session=presentation._session;self._registry=registry;self._session_id=self._session.snapshot().session_id
        self._projectors={ResultTopic.QUESTION:PresentationCardProjector(presentation),ResultTopic.INTERVIEW:InterviewCardProjector(interview)}
        self._lock=RLock();self._clock=clock;self._last_clock=None;self._owner=None
        self._allowed=frozenset();self._closed=False;self._deadline=0.;self._revision=0;self._sequence=0
        self._subscription=None;self._pushed=None;self._next_draft=None
        self._requests=set();self._drop()

    def _drop(self):self._issued=None;self._token=None;self._gate=None;self._draft=None;self._latest_required=False;self._completed=None
    def _encode_card(self,card):
        if not self._synthetic:
            if type(card) is PresentationQuestionCard:
                if not card.transcript_evidence or any(e.origin not in ('android_stt','local_stt','transcript','manual_confirmed') for e in card.transcript_evidence):
                    raise ReviewPublicationDenied()
            elif type(card) is not InterviewDirectionCard:raise ReviewPublicationDenied()
        return encode_review_card(card)
    def _disable(self):
        self._subscription=None;self._pushed=None;self._next_draft=None
        self._allowed=frozenset();self._deadline=0.;self._revision=min(self._revision+1,2**63-1);self._drop()
        if self._revision>=2**63-1:self._closed=True
    def _now(self):
        try:
            value=self._clock()
            if (type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=1e12
                    or self._last_clock is not None and value<self._last_clock):raise ValueError()
        except Exception:
            self._disable();self._closed=True;raise ReviewPublicationDenied() from None
        self._last_clock=value;return value
    def _live(self,topic):
        if self._closed or topic not in self._allowed:raise ReviewPublicationDenied()
        now=self._now()
        if now>=self._deadline:self._disable();raise ReviewPublicationDenied()
        return now
    @staticmethod
    def _background():
        if current_thread() is main_thread():raise ReviewPublicationDenied()
        try:asyncio.get_running_loop()
        except RuntimeError:return
        raise ReviewPublicationDenied()
    def _owned(self):
        self._background()
        if self._owner is not None and current_thread() is not self._owner:raise ReviewPublicationDenied()
    def allow_bodies(self,topics,*,user_confirmed=False,ttl=60):
        """Trusted local body choice only. No wire boolean can invoke this."""
        if (user_confirmed is not True or type(topics) is not frozenset or not topics or not topics<=self.BODY_TOPICS
                or any(type(t) is not ResultTopic for t in topics)
                or type(ttl) not in (int,float) or not math.isfinite(ttl) or not 1<=ttl<=(300 if self._synthetic else 1800)):raise ReviewPublicationDenied()
        with self._lock:
            if self._closed:raise ReviewPublicationDenied()
            now=self._now();self._disable()
            if self._closed:raise ReviewPublicationDenied()
            self._allowed=topics;self._deadline=now+ttl
    def disable(self):
        with self._lock:self._disable()
    def close(self):
        with self._lock:self._disable();self._closed=True
    def metadata(self):
        with self._lock:return dict(allowed_topics=tuple(sorted(t.value for t in self._allowed)),closed=self._closed,
            policy_revision=self._revision,issued_requests=len(self._requests),pending=self._issued is not None,publication_sequence=self._sequence)
    def policy_current(self,revision,topic):
        """Policy metadata only, never source/permission authority."""
        with self._lock:
            try:
                if type(topic) is not ResultTopic:raise ReviewPublicationDenied()
                self._live(topic);return type(revision) is int and revision==self._revision
            except ReviewPublicationDenied:return False
    def prepare(self,gate,wire,draft,cancellation,*,_push=False):
        self._owned()
        if (type(gate) is not OfflineMessageGate or gate._registry is not self._registry or gate._session_id!=self._session_id
                or type(cancellation) is not Cancellation):raise ReviewPublicationDenied()
        try:
            frame=decode_device_json(wire);message=frame.message
            if (message.kind is not DeviceMessageKind.RESULTS or frame.subscription is None or len(frame.subscription.topics)!=1
                    or frame.subscription.topics[0] not in self.BODY_TOPICS or message.session_id!=self._session_id):raise ReviewPublicationDenied()
            topic=frame.subscription.topics[0];projector=self._projectors[topic];digest=hashlib.sha256(message.request_id.encode('ascii')).digest()
            with self._lock:
                self._owned();now=self._live(topic);revision=self._revision
                if (self._issued is not None or cancellation.cancelled or not _push and digest in self._requests
                        or len(self._requests)>=self.MAX_REQUESTS or self._sequence>=2**63-1):raise ReviewPublicationDenied()
                returned=[]
                def authorized(ack,decision,guard):
                    # Authenticated attempts are consumed even if the draft or final fence fails.
                    if not _push:self._requests.add(digest)
                    def consume(ticket,owned):
                        card=projector._project(ticket,owned);self._encode_card(card)
                        expected=self._session.snapshot()
                        def admit():
                            self._live(topic)
                            if (not guard() or cancellation.cancelled or revision!=self._revision
                                    or not self._session.is_current(owned.identity)
                                    or self._now()>=now+self.HANDOFF_SECONDS):raise ReviewPublicationDenied()
                            self._owner=current_thread();self._sequence+=1
                            handle=ReviewPublication(message.sequence,self._sequence,revision,topic,message.request_id,
                                message.connection_id,expected,min(self._deadline,now+self.HANDOFF_SECONDS))
                            self._issued=handle;self._token=cancellation;self._gate=gate;self._draft=owned;returned.append(handle)
                        if not self._session.commit_if_current(owned.identity,cancellation,admit):raise ReviewPublicationDenied()
                        return returned[0]
                    return projector._workflow.with_current_review(draft,cancellation,consume)
                if _push:return gate.with_current_access(DeviceScope.RESULTS,cancellation,lambda d,g:authorized(None,d,g))
                return gate.with_message_access(message,cancellation,authorized)
        except Exception:raise ReviewPublicationDenied() from None
    def prepare_latest(self,gate,wire,cancellation):
        """Worker picks the latest original outbox entry; wire cannot supply it."""
        self._owned()
        if (type(gate) is not OfflineMessageGate or gate._registry is not self._registry or gate._session_id!=self._session_id
                or type(cancellation) is not Cancellation):raise ReviewPublicationDenied()
        try:
            frame=decode_device_json(wire)
            if frame.subscription is None or len(frame.subscription.topics)!=1:raise ReviewPublicationDenied()
            topic=frame.subscription.topics[0]
            if topic not in self.BODY_TOPICS:raise ReviewPublicationDenied()
            with self._lock:
                self._live(topic)
                if self._issued is not None:raise ReviewPublicationDenied()
                def select(decision,guard):
                    # Check RESULTS before even looking up the private outbox.
                    drafts=self._projectors[topic]._workflow.drafts()
                    if not drafts or not guard():raise ReviewPublicationDenied()
                    handle=self.prepare(gate,wire,drafts[-1],cancellation)
                    self._latest_required=True
                    return handle
                return gate.with_current_access(DeviceScope.RESULTS,cancellation,select)
        except Exception:raise ReviewPublicationDenied() from None

    def subscribe(self,gate,wire,cancellation):
        """One local-mode subscription; no draft is required and no body yet leaves."""
        with self._lock:
            self._owned()
            if self._synthetic or self._subscription is not None:raise ReviewPublicationDenied()
            frame=decode_device_json(wire)
            if frame.subscription is None or len(frame.subscription.topics)!=1 or frame.subscription.topics[0] not in self.BODY_TOPICS:raise ReviewPublicationDenied()
            self._live(frame.subscription.topics[0])
            gate.with_message_access(frame.message,cancellation,lambda a,d,g:g() or (_ for _ in ()).throw(ReviewPublicationDenied()))
            self._subscription=(gate,wire)
            return self._revision,frame.subscription.topics[0]

    def prepare_push(self,cancellation):
        with self._lock:
            self._owned()
            if self._subscription is None:return None
            gate,wire=self._subscription
            topic=decode_device_json(wire).subscription.topics[0]
            self._live(topic)
            def select(decision,guard):
                if topic is ResultTopic.QUESTION and self._projectors[topic]._workflow._capture_mobile_cards:
                    if self._issued is not None:raise ReviewPublicationDenied()
                    row=self._projectors[topic]._workflow._take_completed_mobile_card()
                    if row is None:return None
                    card,binding=row;payload=decode_review_card(self._encode_card(card));returned=[]
                    def admit():
                        if not guard() or cancellation.cancelled:raise ReviewPublicationDenied()
                        now=self._live(topic)
                        if self._sequence>=2**63-1:raise ReviewPublicationDenied()
                        self._owner=current_thread();self._sequence+=1
                        message=decode_device_json(wire).message
                        handle=ReviewPublication(message.sequence,self._sequence,self._revision,topic,message.request_id,
                            message.connection_id,self._session.snapshot(),min(self._deadline,now+self.HANDOFF_SECONDS))
                        self._issued=handle;self._token=cancellation;self._gate=gate
                        self._completed=(payload,binding);returned.append(handle)
                    if not self._session._commit_completed_publication(binding,cancellation,admit):return None
                    return returned[0]
                drafts=self._projectors[topic]._workflow.drafts()
                if not drafts or drafts[-1] is self._pushed:return None
                if not guard():raise ReviewPublicationDenied()
                try:
                    handle=self.prepare(gate,wire,drafts[-1],cancellation,_push=True)
                    self._next_draft=drafts[-1];return handle
                except ReviewPublicationDenied:return None  # Changed context: wait for a current owned draft.
            return gate.with_current_access(DeviceScope.RESULTS,cancellation,select)

    def release(self,handle,cancellation):
        """Final worker handoff; transport must separately bound/clear its queue."""
        self._owned()
        with self._lock:
            self._owned()
            if (type(handle) is not ReviewPublication or handle is not self._issued
                    or type(cancellation) is not Cancellation or cancellation is not self._token):raise ReviewPublicationDenied()
            gate=self._gate;draft=self._draft;projector=self._projectors[handle.topic]
            try:
                self._live(handle.topic);returned=[]
                def authorized(decision,guard):
                    if self._completed is not None:
                        payload,binding=self._completed
                        def handoff_completed():
                            if (self._live(handle.topic)>=handle.deadline or handle.policy_revision!=self._revision
                                    or not guard() or cancellation.cancelled):raise ReviewPublicationDenied()
                            value=dict(protocol_version=1,type='review.delivery',connection_id=handle.connection_id,session_id=self._session_id,
                                request_id=handle.request_id,request_sequence=handle.request_sequence,publication_sequence=handle.publication_sequence,
                                policy_revision=handle.policy_revision,topic=handle.topic.value,synthetic=False,payload=payload)
                            wire=json.dumps(value,separators=(',',':'),sort_keys=True,ensure_ascii=False,allow_nan=False).encode('utf-8')
                            if len(wire)>self.MAX_BYTES:raise ReviewPublicationDenied()
                            self._drop();returned.append(wire)
                        if not self._session._commit_completed_publication(binding,cancellation,handoff_completed):raise ReviewPublicationDenied()
                        return
                    def consume(ticket,owned):
                        if self._latest_required and (not projector._workflow._drafts or projector._workflow._drafts[-1] is not owned):
                            raise ReviewPublicationDenied()
                        card=projector._project(ticket,owned);payload=decode_review_card(self._encode_card(card))
                        value=dict(protocol_version=1,type='review.delivery',connection_id=handle.connection_id,session_id=self._session_id,
                            request_id=handle.request_id,request_sequence=handle.request_sequence,publication_sequence=handle.publication_sequence,
                            policy_revision=handle.policy_revision,topic=handle.topic.value,synthetic=self._synthetic,payload=payload)
                        wire=json.dumps(value,separators=(',',':'),sort_keys=True,ensure_ascii=False,allow_nan=False).encode('utf-8')
                        if len(wire)>self.MAX_BYTES:raise ReviewPublicationDenied()
                        def handoff():
                            if (self._live(handle.topic)>=handle.deadline or handle is not self._issued
                                    or handle.policy_revision!=self._revision or not guard() or cancellation.cancelled
                                    or not self._session.is_current(owned.identity)):raise ReviewPublicationDenied()
                            self._pushed=self._next_draft;self._next_draft=None
                            self._drop();returned.append(wire)
                        if not self._session.commit_local_if_current(handle.expected,cancellation,handoff):raise ReviewPublicationDenied()
                    projector._workflow.with_current_review(draft,cancellation,consume)
                gate.with_current_access(DeviceScope.RESULTS,cancellation,authorized)
                return returned[0]
            except Exception:
                self._drop();raise ReviewPublicationDenied() from None
    def discard(self,handle):
        self._owned()
        with self._lock:
            if type(handle) is not ReviewPublication or handle is not self._issued:raise ReviewPublicationDenied()
            self._drop()
