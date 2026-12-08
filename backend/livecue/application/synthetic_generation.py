"""Worker-only explicit synthetic generation through existing grounded workflows.

No queue or thread here. A dedicated bounded worker must call this service; never
run it in Qt/the API loop or the desktop control worker. Success replaces the
same-mode in-memory outbox with the latest owned draft. No automatic resume.
"""
from dataclasses import dataclass,field,replace
from enum import StrEnum
from threading import Lock
from uuid import uuid4
from .engine_session import Snapshot
from .material_presentation import MaterialPresentation
from .experience_interview import ExperienceInterview
from .presentation_contract import encode as presentation_encode,validate as presentation_validate,request_for as presentation_request
from .interview_contract import encode as interview_encode,validate as interview_validate,request_for as interview_request
from ..domain.engines import LLMEngine
from ..providers.contracts import Cancellation,bounded_text,GenerationCause
from ..providers.synthetic_grounded import SyntheticGroundedProvider
from ..providers.process_grounded import ProcessGroundedProvider


class SyntheticGenerationDenied(ValueError):
    def __init__(self):super().__init__('synthetic_generation_unavailable')


class GenerationMode(StrEnum):
    PRESENTATION='presentation'
    INTERVIEW='interview'


@dataclass(frozen=True)
class GenerationCommand:
    mode:GenerationMode
    query:str|None=field(default=None,repr=False)
    difficulty:str|None=None


@dataclass(frozen=True)
class GenerationResult:
    mode:GenerationMode
    status:str
    code:str
    request_id:str
    cause:GenerationCause|None=None

    def __post_init__(self):
        if self.cause is not None and type(self.cause) is not GenerationCause:
            raise ValueError('invalid_generation_cause')


def validate_generation_command(command):
    if type(command) is not GenerationCommand or type(command.mode) is not GenerationMode:raise SyntheticGenerationDenied()
    if command.mode is GenerationMode.PRESENTATION:
        if not bounded_text(command.query,256) or type(command.difficulty) is not str or command.difficulty not in ('easy','medium','hard'):
            raise SyntheticGenerationDenied()
    elif command.query is not None or command.difficulty is not None:raise SyntheticGenerationDenied()


class SyntheticGeneration:
    engine=LLMEngine.LLAMA_CPP_GEMMA
    def _authorization(self):return None
    def __init__(self,presentation,interview,provider,*,synthetic_mode=False):
        if (synthetic_mode is not True or type(presentation) is not MaterialPresentation or type(interview) is not ExperienceInterview
                or presentation._session is not interview._session or type(provider) not in (SyntheticGroundedProvider,ProcessGroundedProvider)
                or presentation._session._registry.resolve('llm',LLMEngine.LLAMA_CPP_GEMMA) is not provider
                or presentation._encode is not presentation_encode or presentation._validate is not presentation_validate
                or interview._encode is not interview_encode or interview._validate is not interview_validate):
            raise SyntheticGenerationDenied()
        self._presentation=presentation;self._interview=interview;self._session=presentation._session
        self._provider=provider;self._busy=Lock();self._owned_results={}

    def run(self,command,expected,cancellation,*,user_confirmed=False):
        validate_generation_command(command)
        if (user_confirmed is not True or type(expected) is not Snapshot or type(cancellation) is not Cancellation
                or not self._busy.acquire(blocking=False)):raise SyntheticGenerationDenied()
        flow=self._presentation if command.mode is GenerationMode.PRESENTATION else self._interview
        ticket=None;retained=False;request_id='synthetic-'+uuid4().hex
        try:
            with self._session._lock:
                state=self._session.snapshot()
                if (cancellation.cancelled or state!=expected or state.paused or state.closed or
                        state.settings.llm.provider is not self.engine or
                        self._session._registry.resolve('llm',state.settings.llm.provider) is not self._provider):
                    raise SyntheticGenerationDenied()
            if command.mode is GenerationMode.PRESENTATION:
                ticket=flow.prepare(request_id,command.query,difficulty=command.difficulty)
            else:ticket=flow.prepare(request_id)
            if ticket.snapshot!=expected or cancellation.cancelled:raise SyntheticGenerationDenied()
            process_provider=type(self._provider) is ProcessGroundedProvider
            if process_provider:
                original_request,_=(presentation_request if command.mode is GenerationMode.PRESENTATION else interview_request)(ticket)
                self._provider._bind_generation(ticket.identity,cancellation,original_request)
            try:result=flow.run(ticket,cancellation,authorization=self._authorization())
            finally:
                if process_provider:self._provider._release_generation(ticket.identity,cancellation)
            if result.status!='completed':
                cause=next((c for c in GenerationCause if c.value==result.code),None) if self.engine is LLMEngine.GROQ else None
                return GenerationResult(command.mode,result.status,result.code,request_id,cause)
            with flow._lock:
                current=flow._tickets.get(ticket.nonce)
                # The local interview commits only this receipt-backed flag with
                # its draft. Preserve every other owned ticket field/final fence.
                if (command.mode is GenerationMode.INTERVIEW and current is not ticket
                        and current==replace(ticket,local_fact_order=True)
                        and getattr(flow,'_local_fact_selection',lambda request:False)(request_id) is True):
                    ticket=current
                with self._session._lock:
                    if cancellation.cancelled or self._session.snapshot()!=expected:raise SyntheticGenerationDenied()
                    owned=[d for d in flow._drafts if d.identity==ticket.identity]
                    if len(owned)!=1 or flow._tickets.get(ticket.nonce) is not ticket:raise SyntheticGenerationDenied()
                    # Keep the ticket required for later owned card projection;
                    # bound successful regenerations to one draft in this mode.
                    flow._drafts[:]=owned;flow._tickets={ticket.nonce:ticket};flow._used={ticket.nonce}
                    result=GenerationResult(command.mode,'completed','synthetic_review_draft_ready',request_id)
                    self._owned_results[command.mode]=result;retained=True
            return result
        except Exception:raise SyntheticGenerationDenied() from None
        finally:
            if ticket is not None and not retained:
                with flow._lock:
                    if flow._tickets.get(ticket.nonce) is ticket:flow._tickets.pop(ticket.nonce)
                    flow._used.discard(ticket.nonce)
                    flow._drafts[:]=[d for d in flow._drafts if d.identity!=ticket.identity]
            self._busy.release()

    def _discard_unpublished(self,result):
        """Trusted worker cleanup of the exact issued result, never a DTO API."""
        if type(result) is not GenerationResult:return False
        with self._busy:
            if self._owned_results.get(result.mode) is not result:return False
            flow=self._presentation if result.mode is GenerationMode.PRESENTATION else self._interview
            with flow._lock:
                flow._drafts[:]=[d for d in flow._drafts if d.identity.request_id!=result.request_id]
                for nonce,ticket in tuple(flow._tickets.items()):
                    if ticket.identity.request_id==result.request_id:
                        flow._tickets.pop(nonce);flow._used.discard(nonce)
                self._owned_results.pop(result.mode)
            return True
