"""Bounded memory-only self-reported experience facts; never invents fact text."""

from dataclasses import dataclass,field,replace
from enum import StrEnum
import re
from threading import RLock
from uuid import uuid4

from .engines import identifier
from .materials import MaterialLibrary,MaterialDenied,TextFormat
from ..providers.contracts import bounded_text


class ExperienceDenied(Exception):pass


class STARSection(StrEnum):
    SITUATION='situation'
    TASK='task'
    ACTION='action'
    RESULT='result'


@dataclass(frozen=True)
class RegisteredFact:
    fact_id: str
    section: STARSection
    start: int
    end: int
    tags: tuple[str,...] = ()


@dataclass(frozen=True)
class ExperienceSnapshot:
    experience_id: str
    revision: int
    content_sha256: str
    text: str = field(repr=False)
    facts: tuple[RegisteredFact,...] = field(repr=False)
    confirmed: bool = False
    confirmation_revision: int | None = None

    @property
    def missing_sections(self):
        return tuple(s.value for s in STARSection if s not in {f.section for f in self.facts})

    def quote(self,fact_id):
        for fact in self.facts:
            if fact.fact_id==fact_id:return self.text[fact.start:fact.end]
        raise ExperienceDenied('experience_fact_not_found')


@dataclass(frozen=True)
class ExperienceSelection:
    nonce: str
    revision: int
    experiences: tuple[ExperienceSnapshot,...] = field(repr=False)


class ExperienceLibrary:
    MAX_EXPERIENCES=64
    MAX_TEXT=2000
    MAX_FACTS=16
    MAX_SELECTED=4
    MAX_SELECTED_TEXT=6000

    def __init__(self):
        self._materials=MaterialLibrary();self._entries={};self._epoch=0;self._selection=None
        self._lock=RLock();self._closed=False

    def _active(self):
        if self._closed:raise ExperienceDenied('experiences_closed')

    def _changed(self):
        self._epoch+=1;self._selection=None

    @classmethod
    def _facts(cls,text,facts):
        if not bounded_text(text,cls.MAX_TEXT) or type(facts) is not tuple or len(facts)>cls.MAX_FACTS:
            raise ExperienceDenied('invalid_experience_text_or_facts')
        seen=set()
        for fact in facts:
            if (type(fact) is not RegisteredFact or not identifier(fact.fact_id,64) or fact.fact_id in seen
                    or type(fact.section) is not STARSection or type(fact.start) is not int or type(fact.end) is not int
                    or not 0<=fact.start<fact.end<=len(text) or fact.end-fact.start>400 or not text[fact.start:fact.end].strip()
                    or type(fact.tags) is not tuple or len(fact.tags)>8
                    or not all(type(t) is str and re.fullmatch(r'[a-z][a-z0-9_:-]{0,63}',t) for t in fact.tags)
                    or len(set(fact.tags))!=len(fact.tags)):
                raise ExperienceDenied('invalid_registered_fact')
            seen.add(fact.fact_id)

    def put(self,experience_id,text,facts=(),*,expected_revision=None):
        if not identifier(experience_id,64):raise ExperienceDenied('invalid_experience_id')
        self._facts(text,facts)
        with self._lock:
            self._active()
            if experience_id not in self._entries and len(self._entries)>=self.MAX_EXPERIENCES:
                raise ExperienceDenied('experience_count_limit')
            try:source=self._materials.put(experience_id,TextFormat.DIRECT,text,expected_revision=expected_revision)
            except MaterialDenied as exc:raise ExperienceDenied(str(exc)) from None
            result=ExperienceSnapshot(experience_id,source.revision,source.content_sha256,text,facts)
            self._entries[experience_id]=result;self._changed();return result

    def get(self,experience_id):
        if not identifier(experience_id,64):raise ExperienceDenied('invalid_experience_id')
        with self._lock:
            self._active()
            if experience_id not in self._entries:raise ExperienceDenied('experience_not_found')
            return self._entries[experience_id]

    def import_unconfirmed(self,snapshots,*,user_confirmed=False,before_commit=None):
        """Atomic bounded memory import. Archived revisions are not live revisions.

        before_commit is trusted local composition, never document/model data.
        Validation/staging failure leaves entries, revisions and selection intact.
        """
        if (user_confirmed is not True or type(snapshots) is not tuple or not 1<=len(snapshots)<=4
                or before_commit is not None and not callable(before_commit)):
            raise ExperienceDenied('experience_import_requires_user_action')
        with self._lock:
            self._active();seen=set()
            for snapshot in snapshots:
                if (type(snapshot) is not ExperienceSnapshot or not identifier(snapshot.experience_id,64)
                        or snapshot.experience_id in seen or snapshot.experience_id in self._entries
                        or type(snapshot.revision) is not int or not 0<snapshot.revision<=2**63-1
                        or snapshot.confirmed is not False or snapshot.confirmation_revision is not None):
                    raise ExperienceDenied('experience_import_collision_or_invalid_source')
                self._facts(snapshot.text,snapshot.facts);seen.add(snapshot.experience_id)
            if len(self._entries)+len(snapshots)>self.MAX_EXPERIENCES:
                raise ExperienceDenied('experience_count_limit')
            staged=self._materials.fork_in_memory();committed=False
            try:
                entries=self._entries.copy();result=[]
                for snapshot in snapshots:
                    source=staged.put(snapshot.experience_id,TextFormat.DIRECT,snapshot.text)
                    if source.content_sha256!=snapshot.content_sha256:
                        raise ExperienceDenied('experience_import_hash_mismatch')
                    imported=ExperienceSnapshot(snapshot.experience_id,source.revision,source.content_sha256,snapshot.text,snapshot.facts)
                    entries[imported.experience_id]=imported;result.append(imported)
                if before_commit is not None and before_commit() is not True:
                    raise ExperienceDenied('cancelled_experience_import')
                old=self._materials;self._materials=staged;self._entries=entries
                self._changed();committed=True;old.close()
                return tuple(result)
            finally:
                if not committed:staged.close()

    def _expected(self,experience_id,revision):
        current=self.get(experience_id)
        if type(revision) is not int or revision!=current.revision:raise ExperienceDenied('experience_revision_conflict')
        return current

    def confirm(self,experience_id,revision,*,user_confirmed=False):
        if user_confirmed is not True:raise ExperienceDenied('fact_confirmation_requires_user_action')
        with self._lock:
            current=self._expected(experience_id,revision)
            if not any(f.section is STARSection.ACTION for f in current.facts):raise ExperienceDenied('registered_action_required')
            self._changed();confirmed=replace(current,confirmed=True,confirmation_revision=self._epoch)
            self._entries[experience_id]=confirmed;return confirmed

    def revoke_confirmation(self,experience_id,revision):
        with self._lock:
            current=self._expected(experience_id,revision);self._changed()
            result=replace(current,confirmed=False,confirmation_revision=None);self._entries[experience_id]=result;return result

    def delete(self,experience_id,*,expected_revision):
        with self._lock:
            self._expected(experience_id,expected_revision)
            self._materials.delete(experience_id,expected_revision=expected_revision)
            del self._entries[experience_id];self._changed()

    def select(self,revisions,*,user_confirmed=False):
        if user_confirmed is not True or type(revisions) is not tuple or len(revisions)>self.MAX_SELECTED:
            raise ExperienceDenied('experience_selection_requires_user_action')
        with self._lock:
            self._active();selected=[];seen=set()
            for item in revisions:
                if type(item) is not tuple or len(item)!=2:raise ExperienceDenied('invalid_experience_selection')
                experience_id,revision=item
                if not identifier(experience_id,64) or experience_id in seen:raise ExperienceDenied('invalid_experience_selection')
                current=self._expected(experience_id,revision)
                if not current.confirmed:raise ExperienceDenied('unconfirmed_experience')
                seen.add(experience_id);selected.append(current)
            if sum(len(s.text) for s in selected)>self.MAX_SELECTED_TEXT:raise ExperienceDenied('selected_experience_size_limit')
            self._changed();self._selection=ExperienceSelection(uuid4().hex,self._epoch,tuple(selected))
            return self._selection

    def validate_selection(self,selection,*,allow_empty=False):
        with self._lock:
            self._active()
            if (type(selection) is not ExperienceSelection or self._selection is not selection
                    or selection.revision!=self._epoch or not allow_empty and not selection.experiences):
                raise ExperienceDenied('experience_selection_stale_or_unowned')
            if any(self._entries.get(s.experience_id) is not s or not s.confirmed for s in selection.experiences):
                raise ExperienceDenied('experience_selection_stale_or_unowned')
            return True

    def close(self):
        with self._lock:
            self._closed=True;self._selection=None;self._entries.clear();self._materials.close()
