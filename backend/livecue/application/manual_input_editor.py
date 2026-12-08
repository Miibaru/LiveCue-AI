"""Worker-only manual speech/question edits; no recording, inference or IO.

Snapshots are display data, never confirmation/generation authority. Shared
session changes invalidate both modes; final mutations hold workflow -> session.
"""
from dataclasses import dataclass,field
from enum import StrEnum
from threading import RLock
from .engine_session import Snapshot
from .material_presentation import MaterialPresentation
from .experience_interview import ExperienceInterview
from .manual_speech import admit_manual_speech
from ..providers.contracts import Cancellation,bounded_text
from ..domain.engines import identifier


class ManualInputDenied(ValueError):
    def __init__(self):super().__init__('manual_input_unavailable')


class ManualInputAction(StrEnum):
    PUT_SPEECH='put_speech'
    DELETE_SPEECH='delete_speech'
    EXCLUDE_SPEECH='exclude_speech'
    UNDO_EXCLUSION='undo_exclusion'
    SET_QUESTION='set_question'
    CONFIRM_QUESTION='confirm_question'
    REVOKE_QUESTION='revoke_question'


@dataclass(frozen=True)
class ManualInputCommand:
    action:ManualInputAction
    segment_id:str|None=None
    expected_revision:int|None=None
    text:str|None=field(default=None,repr=False)


@dataclass(frozen=True)
class ManualSpeechItem:
    segment_id:str
    revision:int
    text:str=field(repr=False)
    origin:str='manual_confirmed'


@dataclass(frozen=True)
class ManualQuestionItem:
    revision:int
    text:str=field(repr=False)
    confirmed:bool
    origin:str


@dataclass(frozen=True)
class ManualInputSnapshot:
    expected:Snapshot
    speech:tuple[ManualSpeechItem,...]=field(repr=False)
    question:ManualQuestionItem|None=field(repr=False)
    version:int
    can_undo_exclusion:bool=False


@dataclass(frozen=True)
class _SpeechExclusion:
    expected:Snapshot
    speech:tuple=field(repr=False)
    origins:tuple=field(repr=False)


def validate_manual_input(command):
    """Bounded GUI-safe shape validation; no backend/data loading."""
    if type(command) is not ManualInputCommand or type(command.action) is not ManualInputAction:
        raise ManualInputDenied()
    if command.action is ManualInputAction.UNDO_EXCLUSION:
        if any(value is not None for value in (command.segment_id,command.expected_revision,command.text)):
            raise ManualInputDenied()
        return
    rev=command.expected_revision
    if rev is not None and (type(rev) is not int or not 1<=rev<=2**31-1):raise ManualInputDenied()
    if command.action in (ManualInputAction.PUT_SPEECH,ManualInputAction.DELETE_SPEECH,ManualInputAction.EXCLUDE_SPEECH):
        if not identifier(command.segment_id,64):raise ManualInputDenied()
    elif command.segment_id is not None:raise ManualInputDenied()
    if command.action in (ManualInputAction.PUT_SPEECH,ManualInputAction.SET_QUESTION):
        limit=2000 if command.action is ManualInputAction.PUT_SPEECH else 1000
        if not bounded_text(command.text,limit):raise ManualInputDenied()
        if rev==2**31-1:raise ManualInputDenied()
    elif command.text is not None or rev is None:raise ManualInputDenied()


class ManualInputEditor:
    def __init__(self,presentation,interview):
        if (type(presentation) is not MaterialPresentation or type(interview) is not ExperienceInterview
                or presentation._session is not interview._session):raise ManualInputDenied()
        self._presentation=presentation;self._interview=interview;self._session=presentation._session
        self._manual_question=None;self._version=0
        self._undo_lock=RLock();self._undo_exclusion=None;self._undo_closed=False

    def discard_exclusion_undo(self,*,close=False):
        """Bounded metadata cleanup; never waits for a workflow or session lock on the UI."""
        with self._undo_lock:
            self._undo_exclusion=None
            self._undo_closed=self._undo_closed or close

    def _current_exclusion(self,state):
        with self._undo_lock:
            record=self._undo_exclusion
            if self._undo_closed or state.closed or record is not None and record.expected!=state:
                self._undo_exclusion=None
                return None
            return record

    def snapshot(self):
        try:
            with self._presentation._lock:
                with self._interview._lock:
                    with self._session._lock:
                        self._presentation._ready();self._interview._ready()
                        speech=tuple(ManualSpeechItem(e.segment_id,e.revision,e.text,
                            self._presentation.transcript_origin(e))
                            for e in self._presentation._speech.values())
                        q=self._interview._question
                        question=None if q is None else ManualQuestionItem(q.revision,q.text,q.confirmed,
                            'manual' if q is self._manual_question else 'question')
                        state=self._session.snapshot()
                        return ManualInputSnapshot(state,speech,question,self._version,
                            self._current_exclusion(state) is not None)
        except Exception:raise ManualInputDenied() from None

    def apply(self,command,expected,cancellation,*,user_confirmed=False):
        if (user_confirmed is not True or type(expected) is not Snapshot or type(cancellation) is not Cancellation):
            raise ManualInputDenied()
        validate_manual_input(command)
        speech=command.action in (ManualInputAction.PUT_SPEECH,ManualInputAction.DELETE_SPEECH,
            ManualInputAction.EXCLUDE_SPEECH,ManualInputAction.UNDO_EXCLUSION)
        flow=self._presentation if speech else self._interview
        try:
            with flow._lock:
                with self._session._lock:
                    flow._ready()
                    if expected.closed or cancellation.cancelled or self._session.snapshot()!=expected:
                        raise ManualInputDenied()
                    if command.action is ManualInputAction.PUT_SPEECH:
                        admit_manual_speech(flow,expected=expected,cancellation=cancellation,segment_id=command.segment_id,
                            revision=1 if command.expected_revision is None else command.expected_revision+1,
                            expected_revision=command.expected_revision,text=command.text,user_confirmed=True)
                    elif command.action in (ManualInputAction.DELETE_SPEECH,ManualInputAction.EXCLUDE_SPEECH):
                        previous=tuple(flow._speech.items())
                        origins=tuple((name,tuple(getattr(flow,name).items())) for name in
                            ('_manual_speech','_stt_speech','_local_speech','_android_speech'))
                        flow.remove_transcript(command.segment_id,expected_revision=command.expected_revision)
                        # Invalidate old requests, then preserve the prior running/paused choice.
                        # This explicit user edit does not open or resume a microphone.
                        if command.action is ManualInputAction.EXCLUDE_SPEECH and not expected.paused:
                            self._session.resume()
                        if command.action is ManualInputAction.EXCLUDE_SPEECH:
                            with self._undo_lock:
                                if not self._undo_closed:
                                    self._undo_exclusion=_SpeechExclusion(self._session.snapshot(),previous,origins)
                    elif command.action is ManualInputAction.UNDO_EXCLUSION:
                        record=self._current_exclusion(expected)
                        if record is None:raise ManualInputDenied()
                        flow._speech=dict(record.speech)
                        for name,values in record.origins:setattr(flow,name,dict(values))
                        flow._touch()
                        if not expected.paused:self._session.resume()
                        self.discard_exclusion_undo()
                    elif command.action is ManualInputAction.SET_QUESTION:
                        self._manual_question=flow.set_question(command.text,expected_revision=command.expected_revision)
                    else:
                        q=flow._question
                        if q is None or q.revision!=command.expected_revision:raise ManualInputDenied()
                        if command.action is ManualInputAction.CONFIRM_QUESTION:
                            if q.confirmed:raise ManualInputDenied()
                            value=flow.confirm_question(q.revision,user_confirmed=True)
                        else:
                            if not q.confirmed:raise ManualInputDenied()
                            flow._selection=None
                            flow.revoke_question();value=flow._question
                        if q is self._manual_question:self._manual_question=value
                    self._version+=1
            # Do not take the other workflow lock while holding this one.
            return self.snapshot()
        except Exception:raise ManualInputDenied() from None
