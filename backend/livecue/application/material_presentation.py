"""Simulation-only presentation composition with an owned material library.

Encoder/validator are trusted composition code, never document/model values.
Worker-only, bounded. Lock order: workflow -> archive -> session/library.
The final session callback writes only the internal memory outbox. The separate
trusted review consumer can perform bounded archive IO under the workflow lock.
"""

from dataclasses import dataclass,field
from collections import deque
import hashlib
from threading import RLock
from uuid import uuid4

from .engine_session import EngineSession,Snapshot
from .material_search import MaterialSearch
from ..domain.engines import identifier
from ..domain.materials import MaterialLibrary
from ..providers.contracts import Cancellation,Identity,TranscriptEvent,bounded_text


class PresentationDenied(Exception):pass


def recent_speech_query(speech):
    """Search the same bounded recent context used for local questions."""
    return ' '.join(event.text for event in tuple(speech)[-3:])[:256]


@dataclass(frozen=True)
class BoundReference:
    source_id: str
    citation: object = field(repr=False)
    source_stream: str|None = None


@dataclass(frozen=True)
class PresentationTicket:
    nonce: str
    identity: Identity
    snapshot: Snapshot
    difficulty: str
    instruction: str = field(repr=False)
    transcripts: tuple = field(repr=False)
    references: tuple = field(repr=False)
    selection: tuple = field(repr=False)
    transcript_origins: tuple = field(default=(),repr=False)
    local_context: bool = False


@dataclass(frozen=True)
class ReferenceUse:
    source_id: str
    start: int
    end: int
    quote: str = field(repr=False)


@dataclass(frozen=True)
class ValidatedPresentation:
    body: str = field(repr=False)
    transcript_ids: tuple[str,...]
    references: tuple[ReferenceUse,...]


@dataclass(frozen=True)
class ReviewedPresentation:
    identity: Identity
    body: str = field(repr=False)
    transcript_ids: tuple[str,...]
    reference_spans: tuple = field(repr=False)
    review_required: bool = True


@dataclass(frozen=True)
class PresentationResult:
    status: str
    code: str


def transcript_source_id(segment_id):
    return 't'+hashlib.sha256(segment_id.encode('ascii')).hexdigest()[:63]


def reference_locator(reference):
    c=reference.citation
    result=f'doc:{c.document_id};chars:{c.start}-{c.end};lines:{c.line_start}-{c.line_end};sha256:{c.content_sha256}'
    if reference.source_stream is not None:
        if reference.source_stream not in ('slide','notes'):raise PresentationDenied('invalid_reference_stream')
        result+=';pptx:'+reference.source_stream
    return result


class MaterialPresentation:
    MAX_TICKETS=128
    MAX_DRAFTS=16
    MAX_TRANSCRIPTS=2

    def __init__(self,session,*,encoder,validator):
        if type(session) is not EngineSession or not callable(encoder) or not callable(validator):
            raise ValueError('Trusted simulation composition required')
        self._session=session;self._encode=encoder;self._validate=validator
        self._library=MaterialLibrary();self._search=MaterialSearch(self._library)
        self._lock=RLock();self._selection=();self._speech={};self._tickets={};self._used=set()
        self._drafts=[];self._closed=False;self._failed=False
        self._completed_cards=deque();self._capture_mobile_cards=False
        self._manual_speech={} # exact admitted event identity, bounded by _speech
        self._stt_speech={} # exact simulated-STT event identity; no capture/real-runtime claim
        self._local_speech={} # audited local engine; opt-in v8 wire, no protected storage
        self._android_speech={} # phone audio transcribed on PC; v7 wire, no protected storage

    def _ready(self):
        if self._closed or self._failed or self._session.snapshot().closed:
            raise PresentationDenied('presentation_unavailable')

    def _touch(self):
        self._completed_cards.clear()
        self._tickets.clear();self._used.clear();self._drafts.clear()
        try:self._session.update_context(expected_revision=self._session.snapshot().context_revision)
        except Exception:
            self._failed=True;raise PresentationDenied('context_update_failed') from None

    def put_material(self,document_id,format,value,*,expected_revision=None,title=None):
        with self._lock:
            self._ready()
            result=self._library.put(document_id,format,value,expected_revision=expected_revision,title=title)
            self._touch();return result

    def delete_material(self,document_id,*,expected_revision):
        with self._lock:
            self._ready();self._library.delete(document_id,expected_revision=expected_revision);self._touch()

    def select_materials(self,selection,*,user_confirmed=False):
        if user_confirmed is not True or type(selection) is not tuple:
            raise PresentationDenied('material_selection_requires_user_action')
        with self._lock:
            self._ready()
            if selection:self._library.select(selection)
            if selection!=self._selection:self._selection=selection;self._touch()

    def transcript_origin(self,event):
        """Trusted current event classification; never infer capture from a string."""
        with self._lock:
            self._ready()
            if type(event) is not TranscriptEvent or self._speech.get(event.segment_id) is not event:
                raise PresentationDenied('unowned_transcript')
            if self._manual_speech.get(event.segment_id) is event:return 'manual_confirmed'
            if self._local_speech.get(event.segment_id) is event:return 'local_stt'
            if self._android_speech.get(event.segment_id) is event:return 'android_stt'
            if self._stt_speech.get(event.segment_id) is event:return 'simulated_stt'
            return 'transcript'

    def put_transcript(self,event,*,expected_revision=None):
        if (type(event) is not TranscriptEvent or event.is_final is not True
                or not identifier(event.segment_id,64) or type(event.revision) is not int
                or not 1<=event.revision<=2**31-1 or not bounded_text(event.text,2000)):
            raise PresentationDenied('bounded_final_transcript_required')
        if not (event.start_sample is None and event.end_sample is None
                or type(event.start_sample) is int and type(event.end_sample) is int
                and 0<=event.start_sample<event.end_sample<=16000*3600):
            raise PresentationDenied('invalid_transcript_time')
        with self._lock:
            self._ready();old=self._speech.get(event.segment_id)
            if (old is None and expected_revision is not None
                    or old is not None and (type(expected_revision) is not int
                    or expected_revision!=old.revision or event.revision<=old.revision)):
                raise PresentationDenied('transcript_revision_conflict')
            if old is None and len(self._speech)>=self.MAX_TRANSCRIPTS:
                if not getattr(self,'local_context',False):raise PresentationDenied('transcript_context_limit')
                victim=next(iter(self._speech));del self._speech[victim]
                self._forget_transcript_origins(victim)
            self._speech[event.segment_id]=event;self._manual_speech.pop(event.segment_id,None);self._stt_speech.pop(event.segment_id,None);self._local_speech.pop(event.segment_id,None);self._android_speech.pop(event.segment_id,None);self._touch()

    def _forget_transcript_origins(self,segment_id):
        for name in ('_manual_speech','_stt_speech','_local_speech','_android_speech'):
            getattr(self,name).pop(segment_id,None)

    def remove_transcript(self,segment_id,*,expected_revision):
        with self._lock:
            self._ready();old=self._speech.get(segment_id)
            if old is None or type(expected_revision) is not int or old.revision!=expected_revision:
                raise PresentationDenied('transcript_revision_conflict')
            del self._speech[segment_id];self._manual_speech.pop(segment_id,None);self._stt_speech.pop(segment_id,None);self._local_speech.pop(segment_id,None);self._android_speech.pop(segment_id,None);self._touch()

    def prepare(self,request_id,query,*,difficulty='medium'):
        if (not identifier(request_id,64) or type(difficulty) is not str
                or difficulty not in {'easy','medium','hard'} or not bounded_text(query,256)):
            raise PresentationDenied('invalid_presentation_request')
        with self._lock:
            self._ready();state=self._session.snapshot()
            if state.paused:raise PresentationDenied('presentation_not_running')
            if not self._speech:raise PresentationDenied('no_confirmed_transcript')
            if len(self._tickets)>=self.MAX_TICKETS:raise PresentationDenied('presentation_ticket_limit')
            if any(t.identity.request_id==request_id for t in self._tickets.values()):raise PresentationDenied('duplicate_presentation_request')
            selection=self._selection;speech=tuple(self._speech.values())
            origins=tuple((e.segment_id,e.revision,self.transcript_origin(e)) for e in speech)
        candidates=self._search.search(query,selection,top_k=4) if selection else ()
        refs=[]
        for candidate in candidates:
            c=candidate.citation
            seed=f'{c.document_id}:{c.revision}:{c.content_sha256}:{c.start}:{c.end}'
            source=self._library.get(c.document_id)
            self._library.validate_citation(c)
            stream=source.pptx_origin.stream if source.pptx_origin is not None else None
            refs.append(BoundReference('r'+hashlib.sha256(seed.encode('ascii')).hexdigest()[:63],c,stream))
        identity=Identity(state.session_id,state.config_revision,state.context_revision,state.epoch,request_id)
        ticket=PresentationTicket(uuid4().hex,identity,state,difficulty,query,speech,tuple(refs),selection,origins,getattr(self,'local_context',False))
        with self._lock:
            self._ready()
            if not self._session.is_current(identity) or selection!=self._selection:
                raise PresentationDenied('stale_presentation_request')
            # Another prepare may have completed while this one searched.
            if len(self._tickets)>=self.MAX_TICKETS or any(t.identity.request_id==request_id for t in self._tickets.values()):
                raise PresentationDenied('presentation_ticket_limit_or_duplicate')
            self._tickets[ticket.nonce]=ticket;return ticket

    def _current(self,ticket,cancellation):
        self._ready()
        if (type(ticket) is not PresentationTicket or self._tickets.get(ticket.nonce) is not ticket
                or not self._session.is_current(ticket.identity) or cancellation.cancelled):
            raise PresentationDenied('cancelled_or_stale_presentation')
        if ticket.selection:self._library.select(ticket.selection)
        for ref in ticket.references:self._library.validate_citation(ref.citation)

    def _resolve(self,ticket,validated):
        if (type(validated) is not ValidatedPresentation or not bounded_text(validated.body,16384)
                or type(validated.transcript_ids) is not tuple or not 1<=len(validated.transcript_ids)<=self.MAX_TRANSCRIPTS
                or not all(type(i) is str for i in validated.transcript_ids)
                or len(set(validated.transcript_ids))!=len(validated.transcript_ids)
                or not set(validated.transcript_ids)<={transcript_source_id(t.segment_id) for t in ticket.transcripts}
                or type(validated.references) is not tuple or len(validated.references)>4):
            raise PresentationDenied('invalid_validated_presentation')
        refs={r.source_id:r.citation for r in ticket.references};spans=[];seen=set()
        for use in validated.references:
            if type(use) is not ReferenceUse or use.source_id not in refs:raise PresentationDenied('unselected_reference')
            bound=refs[use.source_id]
            if (type(use.start) is not int or type(use.end) is not int or type(use.quote) is not str
                    or not bound.start<=use.start<use.end<=bound.end):raise PresentationDenied('invalid_reference_span')
            citation=self._library.cite(bound.document_id,bound.revision,use.start,use.end)
            if citation.quote!=use.quote or citation.content_sha256!=bound.content_sha256:
                raise PresentationDenied('changed_reference_span')
            key=(use.source_id,use.start,use.end)
            if key in seen:raise PresentationDenied('duplicate_reference_span')
            seen.add(key);spans.append((use.source_id,citation))
        return ReviewedPresentation(ticket.identity,validated.body,validated.transcript_ids,tuple(spans))

    def run(self,ticket,cancellation,*,authorization=None,commit_access=None):
        if type(cancellation) is not Cancellation:raise PresentationDenied('cancellation_required')
        with self._lock:
            self._current(ticket,cancellation)
            if ticket.nonce in self._used:raise PresentationDenied('presentation_ticket_consumed')
            if len(self._drafts)>=self.MAX_DRAFTS:raise PresentationDenied('presentation_outbox_full')
            self._used.add(ticket.nonce)
        try:payload=self._encode(ticket)
        except Exception:return PresentationResult('rejected','presentation_encoding_failed')
        try:
            with self._lock:self._current(ticket,cancellation)
        except Exception:return PresentationResult('discarded','cancelled_or_stale_presentation')
        response=self._session.generate(ticket.identity.request_id,payload,snapshot=ticket.snapshot,authorization=authorization)
        if response.status!='completed':return PresentationResult(response.status,response.code)
        try:validated=self._validate(ticket,response.output.raw_json)
        except Exception:return PresentationResult('rejected','invalid_grounded_presentation')
        try:
            def commit():
                with self._lock:
                    self._current(ticket,cancellation);draft=self._resolve(ticket,validated)
                    if len(self._drafts)>=self.MAX_DRAFTS:raise PresentationDenied('presentation_outbox_full')
                    def append():
                        if self._capture_mobile_cards:
                            from .presentation_cards import PresentationCardProjector
                            if len(self._completed_cards)>=8:raise PresentationDenied('mobile_card_queue_full')
                            card=PresentationCardProjector(self)._project(ticket,draft)
                            binding=self._session._completed_publication_key(draft.identity)
                            self._completed_cards.append((card,binding))
                        self._drafts.append(draft)
                    if not self._session.commit_if_current(ticket.identity,cancellation,append):
                        raise PresentationDenied('cancelled_or_stale_presentation')
                    return PresentationResult('completed','review_draft_in_memory')
            # Optional trusted permission fence surrounds bounded commit only,
            # never parsing, model execution, or the event loop.
            return commit() if commit_access is None else commit_access(commit)
        except Exception:return PresentationResult('discarded','cancelled_stale_or_invalid_reference')

    def drafts(self):
        with self._lock:
            self._ready()
            self._drafts=[d for d in self._drafts if self._session.is_current(d.identity)]
            return tuple(self._drafts)

    def _take_completed_mobile_card(self):
        """Private owned FIFO, populated only at successful generation commit."""
        with self._lock:
            while self._completed_cards:
                card,binding=self._completed_cards.popleft()
                if self._session._completed_publication_current(binding):return card,binding
            return None

    def clear_drafts(self):
        with self._lock:self._drafts.clear()

    def dismiss_review(self,draft,cancellation,*,user_confirmed=False):
        """Explicit trusted-local removal of one current owned outbox object.

        Does not revoke copies already displayed/saved, change source material,
        release consumed tickets, or authorize any model/network activity.
        """
        if user_confirmed is not True or type(cancellation) is not Cancellation:
            raise PresentationDenied('review_dismiss_not_admitted')
        with self._lock:
            self._ready()
            if type(draft) is not ReviewedPresentation or not any(d is draft for d in self._drafts):
                raise PresentationDenied('review_dismiss_not_admitted')
            ticket=next((t for t in self._tickets.values() if t.identity==draft.identity),None)
            if ticket is None:raise PresentationDenied('review_dismiss_not_admitted')
            self._current(ticket,cancellation)
            def remove():
                if not any(d is draft for d in self._drafts):raise PresentationDenied('review_dismiss_not_admitted')
                self._drafts[:]=[d for d in self._drafts if d is not draft]
            if not self._session.commit_if_current(draft.identity,cancellation,remove):
                raise PresentationDenied('review_dismiss_not_admitted')
            return True

    def uses_session(self,session):
        """Trusted composition identity check, not a wire authentication API."""
        with self._lock:
            self._ready();return session is self._session

    def with_current_review(self,draft,cancellation,consume):
        """Serialize trusted archive consumption against material edits.

        Runs WITHOUT holding the session lock. A storage consumer must apply its
        own final session/consent/cancellation commit fence. Never run network or
        UI callbacks here. Returned copies alone are not save authorization.
        """
        if type(cancellation) is not Cancellation or not callable(consume):
            raise PresentationDenied('trusted_review_consumer_required')
        with self._lock:
            self._ready()
            if type(draft) is not ReviewedPresentation or not any(d is draft for d in self._drafts):
                raise PresentationDenied('review_not_owned_or_revoked')
            ticket=next((t for t in self._tickets.values() if t.identity==draft.identity),None)
            if ticket is None:raise PresentationDenied('review_context_unavailable')
            self._current(ticket,cancellation)
            for _,citation in draft.reference_spans:self._library.validate_citation(citation)
            return consume(ticket,draft)

    def close(self):
        with self._lock:
            self._completed_cards.clear()
            self._closed=True;self._tickets.clear();self._used.clear();self._drafts.clear();self._speech.clear()
            self._manual_speech.clear();self._stt_speech.clear();self._local_speech.clear();self._android_speech.clear();self._library.close();self._session.stop()
