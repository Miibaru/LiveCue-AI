"""Worker-only simulated interview direction from confirmed registered facts.

Owns its memory library. No detection, UI, file/DB/model or network transport.
Trusted encoder/validator only; final session callback writes memory only.
"""

from dataclasses import dataclass,field,replace
import re
from threading import RLock
from uuid import uuid4

from .engine_session import EngineSession,Snapshot
from ..domain.engines import identifier
from ..domain.experiences import ExperienceLibrary,ExperienceSelection,ExperienceSnapshot,STARSection
from ..providers.contracts import Cancellation,Identity,bounded_text


class InterviewDenied(Exception):pass
class InterviewClarify(Exception):pass


@dataclass(frozen=True)
class ExperienceLineage:
    """Opaque per-registration continuity; equality never grants ownership."""
    experience_id: str


@dataclass(frozen=True)
class ConfirmedQuestion:
    revision: int
    text: str = field(repr=False)
    confirmed: bool = False


@dataclass(frozen=True)
class InterviewTicket:
    nonce: str
    identity: Identity
    snapshot: Snapshot
    question: ConfirmedQuestion = field(repr=False)
    selection: ExperienceSelection = field(repr=False)
    required_tags: tuple[str,...]
    local_fact_order:bool=False


@dataclass(frozen=True)
class FactUse:
    experience_id: str
    revision: int
    fact_id: str
    section: STARSection
    start: int
    end: int
    quote: str = field(repr=False)


@dataclass(frozen=True)
class ValidatedInterview:
    body: str = field(repr=False)
    facts: tuple[FactUse,...] = field(repr=False)


@dataclass(frozen=True)
class ReviewedInterview:
    identity: Identity
    body: str = field(repr=False)
    facts: tuple[FactUse,...] = field(repr=False)
    review_required: bool = True


@dataclass(frozen=True)
class InterviewResult:
    status: str
    code: str


class ExperienceInterview:
    MAX_TICKETS=128
    MAX_DRAFTS=16

    def __init__(self,session,*,encoder,validator):
        if type(session) is not EngineSession or not callable(encoder) or not callable(validator):
            raise ValueError('Trusted simulated interview composition required')
        self._session=session;self._encode=encoder;self._validate=validator
        self._library=ExperienceLibrary();self._selection=None;self._question=None
        self._lock=RLock();self._tickets={};self._used=set();self._drafts=[];self._closed=False;self._failed=False
        self._lineages={}

    def _ready(self):
        if self._closed or self._failed or self._session.snapshot().closed:raise InterviewDenied('interview_unavailable')

    def _changed(self):
        self._tickets.clear();self._used.clear();self._drafts.clear()
        try:self._session.update_context(expected_revision=self._session.snapshot().context_revision)
        except Exception:
            self._failed=True;raise InterviewDenied('interview_context_update_failed') from None

    def put_experience(self,experience_id,text,facts=(),*,expected_revision=None):
        with self._lock:
            self._ready();result=self._library.put(experience_id,text,facts,expected_revision=expected_revision)
            if experience_id not in self._lineages:self._lineages[experience_id]=ExperienceLineage(experience_id)
            self._selection=None;self._changed();return result

    def confirm_experience(self,experience_id,revision,*,user_confirmed=False):
        with self._lock:
            self._ready();result=self._library.confirm(experience_id,revision,user_confirmed=user_confirmed)
            self._selection=None;self._changed();return result

    def revoke_experience(self,experience_id,revision):
        with self._lock:
            self._ready();self._library.revoke_confirmation(experience_id,revision);self._selection=None;self._changed()

    def delete_experience(self,experience_id,*,expected_revision):
        with self._lock:
            self._ready();self._library.delete(experience_id,expected_revision=expected_revision)
            self._lineages.pop(experience_id,None)
            self._selection=None;self._changed()

    def select_experiences(self,revisions,*,user_confirmed=False):
        with self._lock:
            self._ready();selection=self._library.select(revisions,user_confirmed=user_confirmed)
            self._selection=selection;self._changed();return selection

    def uses_session(self,session):
        with self._lock:
            self._ready();return self._session is session

    def get_experience(self,experience_id):
        with self._lock:
            self._ready();return self._library.get(experience_id)

    def import_experiences(self,snapshots,cancellation,*,expected_snapshot,user_confirmed=False,source_fence=None):
        """Trusted archive consumer; workflow -> source archive -> session order."""
        if user_confirmed is not True or type(cancellation) is not Cancellation or not callable(source_fence):
            raise InterviewDenied('experience_import_requires_user_action_and_source')
        with self._lock:
            self._ready();result=[]
            def register():
                imported=self._library.import_unconfirmed(snapshots,user_confirmed=True,
                    before_commit=lambda:not cancellation.cancelled and self._session.snapshot()==expected_snapshot)
                for current in imported:self._lineages[current.experience_id]=ExperienceLineage(current.experience_id)
                self._selection=None;self._changed();result.extend(imported)
            def commit():
                if self._session.commit_local_if_current(expected_snapshot,cancellation,register):
                    return tuple(result)
                return None
            if source_fence(commit) is not True:
                raise InterviewDenied('cancelled_or_stale_experience_import')
            return tuple(result)

    def experience_is_current(self,snapshot):
        with self._lock:
            try:
                self._ready()
                return type(snapshot) is ExperienceSnapshot and self._library.get(snapshot.experience_id) is snapshot
            except Exception:return False

    def experience_lineage(self,snapshot):
        with self._lock:
            self._ready()
            if not self.experience_is_current(snapshot):raise InterviewDenied('experience_not_current')
            return self._lineages[snapshot.experience_id]

    def lineage_is_current(self,lineage):
        with self._lock:
            try:
                self._ready()
                return type(lineage) is ExperienceLineage and self._lineages.get(lineage.experience_id) is lineage
            except Exception:return False

    def with_current_experience(self,snapshot,cancellation,consumer):
        """Trusted worker consumer under workflow lock; no session lock first."""
        if type(cancellation) is not Cancellation or not callable(consumer):
            raise InterviewDenied('experience_consumer_required')
        with self._lock:
            self._ready()
            if cancellation.cancelled or not self.experience_is_current(snapshot):
                raise InterviewDenied('cancelled_or_stale_experience')
            state=self._session.snapshot()
            if state.closed:raise InterviewDenied('interview_unavailable')
            return consumer(snapshot,state)

    def set_question(self,text,*,expected_revision=None):
        if not bounded_text(text,1000):raise InterviewDenied('bounded_question_required')
        with self._lock:
            self._ready();old=self._question
            if (old is None and expected_revision is not None or old is not None
                    and (type(expected_revision) is not int or expected_revision!=old.revision)):
                raise InterviewDenied('question_revision_conflict')
            self._question=ConfirmedQuestion(old.revision+1 if old else 1,text)
            self._selection=None;self._changed();return self._question

    def confirm_question(self,revision,*,user_confirmed=False):
        if user_confirmed is not True:raise InterviewDenied('question_confirmation_requires_user_action')
        with self._lock:
            self._ready()
            if self._question is None or type(revision) is not int or revision!=self._question.revision:
                raise InterviewDenied('question_revision_conflict')
            self._question=replace(self._question,confirmed=True);self._changed();return self._question

    def revoke_question(self):
        with self._lock:
            self._ready()
            if self._question is not None:self._question=replace(self._question,confirmed=False)
            self._changed()

    def prepare(self,request_id,*,required_tags=()):
        if (not identifier(request_id,64) or type(required_tags) is not tuple or len(required_tags)>8
                or not all(type(t) is str and re.fullmatch(r'[a-z][a-z0-9_:-]{0,63}',t) for t in required_tags)
                or len(set(required_tags))!=len(required_tags)):
            raise InterviewDenied('invalid_interview_request')
        with self._lock:
            self._ready();state=self._session.snapshot()
            if state.paused:raise InterviewDenied('interview_not_running')
            if self._question is None or not self._question.confirmed:raise InterviewDenied('question_confirmation_required')
            if self._selection is None:raise InterviewDenied('experience_selection_required')
            self._library.validate_selection(self._selection)
            if any(not set(required_tags)<={t for f in s.facts for t in f.tags} for s in self._selection.experiences):
                raise InterviewDenied('required_registered_facts_missing')
            if len(self._tickets)>=self.MAX_TICKETS or any(t.identity.request_id==request_id for t in self._tickets.values()):
                raise InterviewDenied('interview_request_limit_or_duplicate')
            identity=Identity(state.session_id,state.config_revision,state.context_revision,state.epoch,request_id)
            ticket=InterviewTicket(uuid4().hex,identity,state,self._question,self._selection,required_tags)
            self._tickets[ticket.nonce]=ticket;return ticket

    def _current(self,ticket,cancellation):
        self._ready()
        if (type(ticket) is not InterviewTicket or self._tickets.get(ticket.nonce) is not ticket
                or ticket.question is not self._question or ticket.selection is not self._selection
                or not self._question.confirmed or cancellation.cancelled or not self._session.is_current(ticket.identity)):
            raise InterviewDenied('cancelled_or_stale_interview')
        self._library.validate_selection(ticket.selection)

    def _resolve(self,ticket,validated):
        if (type(validated) is not ValidatedInterview or not bounded_text(validated.body,16384)
                or type(validated.facts) is not tuple or not 1<=len(validated.facts)<=32):
            raise InterviewDenied('invalid_validated_interview')
        catalog={s.experience_id:s for s in ticket.selection.experiences};seen=set();sections={}
        for use in validated.facts:
            if type(use) is not FactUse or type(use.experience_id) is not str or use.experience_id not in catalog:
                raise InterviewDenied('unselected_interview_fact')
            source=catalog[use.experience_id];facts={f.fact_id:f for f in source.facts}
            if type(use.fact_id) is not str or use.fact_id not in facts:raise InterviewDenied('unknown_interview_fact')
            fact=facts[use.fact_id];key=(use.experience_id,use.fact_id)
            if (key in seen or type(use.revision) is not int or use.revision!=source.revision
                    or type(use.start) is not int or type(use.end) is not int or type(use.section) is not STARSection
                    or (use.start,use.end,use.section)!=(fact.start,fact.end,fact.section)
                    or type(use.quote) is not str or use.quote!=source.text[fact.start:fact.end]):
                raise InterviewDenied('changed_interview_fact')
            seen.add(key);sections.setdefault(use.experience_id,set()).add(use.section)
        selected=set(sections)
        if (not selected or not selected<=set(catalog) or not ticket.local_fact_order and selected!=set(catalog)
                or any(STARSection.ACTION not in values for values in sections.values())):
            raise InterviewDenied('selected_experience_or_action_missing')
        return ReviewedInterview(ticket.identity,validated.body,validated.facts)

    def run(self,ticket,cancellation,*,authorization=None):
        if type(cancellation) is not Cancellation:raise InterviewDenied('cancellation_required')
        with self._lock:
            self._current(ticket,cancellation)
            if ticket.nonce in self._used:raise InterviewDenied('interview_ticket_consumed')
            if len(self._drafts)>=self.MAX_DRAFTS:raise InterviewDenied('interview_outbox_full')
            self._used.add(ticket.nonce)
        try:payload=self._encode(ticket)
        except Exception:return InterviewResult('rejected','interview_encoding_failed')
        try:
            with self._lock:self._current(ticket,cancellation)
        except Exception:return InterviewResult('discarded','cancelled_or_stale_interview')
        response=self._session.generate(ticket.identity.request_id,payload,snapshot=ticket.snapshot,authorization=authorization)
        if response.status!='completed':return InterviewResult(response.status,response.code)
        # Provider-owned success receipt, never a field supplied by the model.
        # Keep the original owned ticket for the caller's final identity fence.
        selected=getattr(self,'_local_fact_selection',lambda request:False)(ticket.identity.request_id) is True
        validation_ticket=replace(ticket,local_fact_order=True) if selected else ticket
        try:validated=self._validate(validation_ticket,response.output.raw_json)
        except InterviewClarify:
            try:
                with self._lock:self._current(ticket,cancellation)
            except Exception:return InterviewResult('discarded','cancelled_or_stale_interview')
            return InterviewResult('clarify','missing_experience_facts')
        except Exception:return InterviewResult('rejected','invalid_grounded_interview')
        try:
            with self._lock:
                self._current(ticket,cancellation);draft=self._resolve(validation_ticket,validated)
                if len(self._drafts)>=self.MAX_DRAFTS:raise InterviewDenied('interview_outbox_full')
                def commit():
                    self._tickets[ticket.nonce]=validation_ticket
                    self._drafts.append(draft)
                if not self._session.commit_if_current(ticket.identity,cancellation,commit):
                    raise InterviewDenied('cancelled_or_stale_interview')
                return InterviewResult('completed','interview_review_draft_in_memory')
        except Exception:return InterviewResult('discarded','cancelled_stale_or_invalid_fact')

    def drafts(self):
        with self._lock:
            self._ready();self._drafts=[d for d in self._drafts if self._session.is_current(d.identity)]
            return tuple(self._drafts)

    def dismiss_review(self,draft,cancellation,*,user_confirmed=False):
        """Explicit removal of one current owned review, not its saved copies.

        Does not parse/re-generate the body or restore consumed request rights.
        Call from a trusted local worker; GUI handoff is a separate adapter.
        """
        if user_confirmed is not True or type(cancellation) is not Cancellation:
            raise InterviewDenied('interview_review_dismiss_not_admitted')
        with self._lock:
            self._ready()
            if type(draft) is not ReviewedInterview or not any(d is draft for d in self._drafts):
                raise InterviewDenied('interview_review_dismiss_not_admitted')
            ticket=next((t for t in self._tickets.values() if t.identity==draft.identity),None)
            if ticket is None:raise InterviewDenied('interview_review_dismiss_not_admitted')
            self._current(ticket,cancellation)
            def remove():
                if not any(d is draft for d in self._drafts):raise InterviewDenied('interview_review_dismiss_not_admitted')
                self._drafts[:]=[d for d in self._drafts if d is not draft]
            if not self._session.commit_if_current(draft.identity,cancellation,remove):
                raise InterviewDenied('interview_review_dismiss_not_admitted')
            return True

    def with_current_review(self,draft,cancellation,consume):
        """Trusted bounded local consumer under workflow ownership fence.

        No session lock is held during consume; the consumer must apply a final
        session/cancellation fence. Never run network, model or UI callbacks.
        """
        if type(cancellation) is not Cancellation or not callable(consume):raise InterviewDenied('trusted_review_consumer_required')
        with self._lock:
            self._ready()
            if type(draft) is not ReviewedInterview or not any(owned is draft for owned in self._drafts):
                raise InterviewDenied('interview_review_not_owned')
            ticket=next((ticket for ticket in self._tickets.values() if ticket.identity==draft.identity),None)
            if ticket is None:raise InterviewDenied('interview_review_context_unavailable')
            self._current(ticket,cancellation)
            self._resolve(ticket,ValidatedInterview(draft.body,draft.facts))
            return consume(ticket,draft)

    def close(self):
        with self._lock:
            self._closed=True;self._drafts.clear();self._tickets.clear();self._used.clear();self._selection=None;self._question=None
            self._lineages.clear()
            self._library.close();self._session.stop()
