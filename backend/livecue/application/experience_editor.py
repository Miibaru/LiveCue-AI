"""Worker-only transactional registration of user-supplied STAR fact text.

No inference, file/DB, UI or network operations. Confirmation is self-report,
not independent verification. Display snapshots cannot authorize generation.
"""
from dataclasses import dataclass,field
from enum import StrEnum

from .engine_session import Snapshot
from .experience_interview import ExperienceInterview,ExperienceLineage
from ..domain.engines import identifier
from ..domain.experiences import ExperienceLibrary,ExperienceSnapshot,RegisteredFact,STARSection
from ..providers.contracts import Cancellation


class ExperienceEditDenied(ValueError):
    def __init__(self):super().__init__('experience_edit_unavailable')


class ExperienceEditAction(StrEnum):
    PUT='put'
    CONFIRM='confirm'
    REVOKE='revoke'
    DELETE='delete'
    SELECT='select'


@dataclass(frozen=True)
class ExperienceFactDraft:
    fact_id:str
    section:STARSection
    text:str=field(repr=False)
    tags:tuple[str,...]=()


@dataclass(frozen=True)
class ExperienceEditCommand:
    action:ExperienceEditAction
    experience_id:str|None=None
    expected_revision:int|None=None
    title:str|None=field(default=None,repr=False)
    facts:tuple[ExperienceFactDraft,...]=field(default=(),repr=False)
    notes:str=field(default='',repr=False)
    selection:tuple=()


@dataclass(frozen=True)
class ExperienceEditorItem:
    source:ExperienceSnapshot=field(repr=False)
    title:str=field(repr=False)
    facts:tuple[ExperienceFactDraft,...]=field(repr=False)
    notes:str=field(repr=False)
    selected:bool


@dataclass(frozen=True)
class ExperienceEditorSnapshot:
    expected:Snapshot
    items:tuple[ExperienceEditorItem,...]=field(repr=False)
    selection:tuple
    version:int


def validate_experience_command(command):
    """GUI-safe shape/length checks only; factual parsing is worker-only."""
    if type(command) is not ExperienceEditCommand or type(command.action) is not ExperienceEditAction:
        raise ExperienceEditDenied()
    if type(command.facts) is not tuple or type(command.selection) is not tuple or type(command.notes) is not str:
        raise ExperienceEditDenied()
    if command.action is ExperienceEditAction.SELECT:
        if (command.experience_id is not None or command.expected_revision is not None or
                command.title is not None or command.facts or command.notes or
                len(command.selection)>ExperienceLibrary.MAX_SELECTED):raise ExperienceEditDenied()
        seen=set()
        for item in command.selection:
            if (type(item) is not tuple or len(item)!=2 or not identifier(item[0],64) or
                    type(item[1]) is not int or item[1]<1 or item[0] in seen):raise ExperienceEditDenied()
            seen.add(item[0])
        return
    if not identifier(command.experience_id,64) or command.selection:raise ExperienceEditDenied()
    if command.expected_revision is not None and (type(command.expected_revision) is not int or command.expected_revision<1):
        raise ExperienceEditDenied()
    if command.action is not ExperienceEditAction.PUT:
        if command.expected_revision is None or command.title is not None or command.facts or command.notes:
            raise ExperienceEditDenied()
        return
    if (type(command.title) is not str or not 1<=len(command.title)<=120 or not command.title.strip() or
            any(ord(c)<32 or ord(c)==127 or 0xD800<=ord(c)<=0xDFFF for c in command.title) or
            len(command.facts)>ExperienceLibrary.MAX_FACTS or len(command.notes)>ExperienceLibrary.MAX_TEXT):
        raise ExperienceEditDenied()
    seen=set()
    for fact in command.facts:
        if (type(fact) is not ExperienceFactDraft or not identifier(fact.fact_id,64) or fact.fact_id in seen or
                type(fact.section) is not STARSection or type(fact.text) is not str or len(fact.text)>400 or
                type(fact.tags) is not tuple or len(fact.tags)>8 or
                any(type(t) is not str or not 1<=len(t)<=64 for t in fact.tags)):
            raise ExperienceEditDenied()
        seen.add(fact.fact_id)


def _compose(command):
    """Exact supplied row text plus newline separators; notes have no fact span."""
    pieces=[];facts=[];offset=0
    for draft in command.facts:
        if not draft.text.strip():
            if draft.tags:raise ExperienceEditDenied()
            continue
        if pieces:pieces.append('\n');offset+=1
        pieces.append(draft.text)
        facts.append(RegisteredFact(draft.fact_id,draft.section,offset,offset+len(draft.text),draft.tags))
        offset+=len(draft.text)
    if command.notes:
        if pieces:pieces.append('\n')
        pieces.append(command.notes)
    text=''.join(pieces)
    ExperienceLibrary._facts(text,tuple(facts))
    return text,tuple(facts)


def _drafts_and_notes(source):
    drafts=tuple(ExperienceFactDraft(f.fact_id,f.section,source.quote(f.fact_id),f.tags) for f in source.facts)
    covered=[False]*len(source.text)
    for fact in source.facts:
        for i in range(fact.start,fact.end):covered[i]=True
    notes=''.join(c for i,c in enumerate(source.text) if not covered[i])
    # Separating whitespace remains unregistered text; do not infer new facts.
    return drafts,notes


class ExperienceEditor:
    def __init__(self,workflow):
        if type(workflow) is not ExperienceInterview:raise ExperienceEditDenied()
        self._workflow=workflow;self._session=workflow._session
        self._titles={};self._notes={};self._version=0

    def _ready(self,expected,cancellation):
        if (type(expected) is not Snapshot or type(cancellation) is not Cancellation or
                expected.closed or cancellation.cancelled):raise ExperienceEditDenied()
        self._workflow._ready()
        if self._session.snapshot()!=expected:raise ExperienceEditDenied()

    def snapshot(self):
        flow=self._workflow
        try:
            with flow._lock:
                with self._session._lock:
                    flow._ready();state=self._session.snapshot();library=flow._library
                    with library._lock:
                        library._active();selection=flow._selection
                        chosen=tuple((e.experience_id,e.revision) for e in selection.experiences) if selection is not None else ()
                        items=[]
                        for source in library._entries.values():
                            drafts,notes=_drafts_and_notes(source)
                            saved=self._notes.get(source.experience_id)
                            if saved is not None and saved[0]==source.revision:notes=saved[1]
                            items.append(ExperienceEditorItem(source,self._titles.get(source.experience_id,source.experience_id),
                                drafts,notes,(source.experience_id,source.revision) in chosen))
                        return ExperienceEditorSnapshot(state,tuple(items),chosen,self._version)
        except Exception:raise ExperienceEditDenied() from None

    def apply(self,command,expected,cancellation,*,user_confirmed=False):
        if user_confirmed is not True:raise ExperienceEditDenied()
        validate_experience_command(command)
        flow=self._workflow;staged=None;committed=False
        try:
            with flow._lock:
                with self._session._lock:
                    self._ready(expected,cancellation);original=flow._library
                    with original._lock:
                        original._active();epoch=original._epoch;selection=flow._selection
                        version=self._version;titles=self._titles.copy();notes=self._notes.copy();lineages=flow._lineages.copy()
                        staged=ExperienceLibrary();staged._materials.close()
                        staged._materials=original._materials.fork_in_memory()
                        staged._entries=original._entries.copy();staged._epoch=epoch;staged._selection=original._selection

            if command.action is ExperienceEditAction.PUT:
                text,facts=_compose(command)
                source=staged.put(command.experience_id,text,facts,expected_revision=command.expected_revision)
                titles[command.experience_id]=command.title
                notes[command.experience_id]=(source.revision,command.notes)
                if command.experience_id not in lineages:lineages[command.experience_id]=ExperienceLineage(command.experience_id)
            elif command.action is ExperienceEditAction.DELETE:
                staged.delete(command.experience_id,expected_revision=command.expected_revision)
                titles.pop(command.experience_id,None);lineages.pop(command.experience_id,None)
                notes.pop(command.experience_id,None)
            elif command.action is ExperienceEditAction.CONFIRM:
                staged.confirm(command.experience_id,command.expected_revision,user_confirmed=True)
            elif command.action is ExperienceEditAction.REVOKE:
                staged.revoke_confirmation(command.experience_id,command.expected_revision)
            else:
                staged.select(command.selection,user_confirmed=True)

            with flow._lock:
                with self._session._lock:
                    self._ready(expected,cancellation)
                    if (flow._library is not original or original._epoch!=epoch or
                            flow._selection is not selection or self._version!=version):raise ExperienceEditDenied()
                    flow._library=staged;flow._selection=staged._selection;flow._lineages=lineages
                    self._titles={key:value for key,value in titles.items() if key in staged._entries}
                    self._notes={key:value for key,value in notes.items() if key in staged._entries}
                    self._version+=1;committed=True;flow._changed()
                    return self.snapshot()
        except Exception:raise ExperienceEditDenied() from None
        finally:
            if staged is not None and not committed:staged.close()
