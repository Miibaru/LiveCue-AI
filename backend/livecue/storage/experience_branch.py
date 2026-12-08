"""Pure bounded branch planning; no DB creation or approval authority.

The application must authenticate the source and own the exact live objects.
Canonical archive revisions and current-memory revisions are separate domains.
"""
from dataclasses import dataclass,field,replace
import hashlib
import re

from ..domain.experiences import ExperienceSnapshot
from .experience_codec import (HistoricalExperience,encode_experience,decode_experience_history,
    encode_experience_history,MAX_HISTORY_EVENTS)


class ExperienceBranchDenied(ValueError):
    def __init__(self):super().__init__('invalid_experience_branch_plan')


@dataclass(frozen=True)
class ExperienceRevisionBinding:
    experience_id: str
    source_revision: int
    source_event_sequence: int
    source_record_sha256: str
    live_base: ExperienceSnapshot = field(repr=False)


@dataclass(frozen=True)
class ExperienceBranchPlan:
    writer_namespace: str
    source_generation: int
    source_history_sha256: str
    history_payload: bytes = field(repr=False)
    bindings: tuple[ExperienceRevisionBinding,...] = field(repr=False)
    # One origin per branch event. None is a new re-confirmation-required state.
    event_origins: tuple[tuple[int,int|None],...]


def _record(historical,sequence=None):
    snapshot=replace(historical.snapshot,confirmed=historical.historically_confirmed,
                     confirmation_revision=historical.historical_confirmation_revision)
    return encode_experience(snapshot,event_sequence=historical.event_sequence if sequence is None else sequence)


def build_branch_plan(history,live_snapshots,*,source_generation,writer_namespace):
    """Copy only selected histories; latest branch state is always unconfirmed.

    Plan bytes are sensitive plaintext and must remain in bounded memory until a
    future protected writer. Hashes identify content, never authenticate it.
    """
    try:
        if (type(history) is not tuple or not 0<len(history)<=MAX_HISTORY_EVENTS
                or not all(type(h) is HistoricalExperience for h in history)
                or type(live_snapshots) is not tuple or not 1<=len(live_snapshots)<=4
                or type(source_generation) is not int or not 0<source_generation<2**63-1
                or type(writer_namespace) is not str or not re.fullmatch('[0-9a-f]{32}',writer_namespace)):
            raise ExperienceBranchDenied()
        source_payload=encode_experience_history(tuple(_record(h) for h in history))
        verified=decode_experience_history(source_payload)
        latest={h.snapshot.experience_id:h for h in verified}
        bindings=[];selected=set()
        for current in live_snapshots:
            if type(current) is not ExperienceSnapshot:raise ExperienceBranchDenied()
            encode_experience(current,event_sequence=1)
            if current.experience_id in selected or current.experience_id not in latest or current.confirmed is not False or current.confirmation_revision is not None:
                raise ExperienceBranchDenied()
            source=latest[current.experience_id]
            if (current.text,current.facts,current.content_sha256)!=(source.snapshot.text,source.snapshot.facts,source.snapshot.content_sha256):
                raise ExperienceBranchDenied()
            selected.add(current.experience_id)
            bindings.append(ExperienceRevisionBinding(current.experience_id,source.snapshot.revision,
                source.event_sequence,hashlib.sha256(_record(source)).hexdigest(),current))
        records=[];origins=[]
        for h in verified:
            if h.snapshot.experience_id in selected:
                records.append(_record(h,len(records)+1));origins.append((len(records),h.event_sequence))
        for binding in bindings:
            h=latest[binding.experience_id]
            if h.historically_confirmed:
                records.append(encode_experience(h.snapshot,event_sequence=len(records)+1))
                origins.append((len(records),None))
        payload=encode_experience_history(tuple(records))
        return ExperienceBranchPlan(writer_namespace,source_generation,hashlib.sha256(source_payload).hexdigest(),
            payload,tuple(bindings),tuple(origins))
    except Exception:raise ExperienceBranchDenied() from None


def map_live_revision(binding,current):
    """Pure conversion only. A future writer must separately check ownership.

    A live revision at/after the imported base maps monotonically from the
    canonical archive base; gaps caused by other experience edits are retained.
    """
    try:
        if type(binding) is not ExperienceRevisionBinding or type(current) is not ExperienceSnapshot:
            raise ExperienceBranchDenied()
        base=binding.live_base
        if (type(base) is not ExperienceSnapshot or current.experience_id!=binding.experience_id
                or base.experience_id!=binding.experience_id or type(binding.source_revision) is not int
                or not 0<binding.source_revision<=2**63-1 or type(binding.source_event_sequence) is not int
                or not 0<binding.source_event_sequence<=MAX_HISTORY_EVENTS
                or type(binding.source_record_sha256) is not str or not re.fullmatch('[0-9a-f]{64}',binding.source_record_sha256)
                or base.confirmed is not False or base.confirmation_revision is not None):raise ExperienceBranchDenied()
        encode_experience(base,event_sequence=1);encode_experience(current,event_sequence=1)
        if current.revision<base.revision:raise ExperienceBranchDenied()
        if current.revision==base.revision and (current.text,current.facts,current.content_sha256)!=(base.text,base.facts,base.content_sha256):
            raise ExperienceBranchDenied()
        revision=binding.source_revision+current.revision-base.revision
        if revision>2**63-1:raise ExperienceBranchDenied()
        return replace(current,revision=revision)
    except Exception:raise ExperienceBranchDenied() from None
