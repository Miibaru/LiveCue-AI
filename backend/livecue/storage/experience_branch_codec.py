"""Versioned branch data only. Decode never returns live revision bindings.

Plaintext bytes must remain in bounded memory until a protected store consumes
them. Checksums identify corruption, not authenticity or runtime permissions.
"""
from dataclasses import dataclass,field,replace
import hashlib
import hmac
import json
import re

from ..domain.engines import identifier
from .experience_branch import ExperienceBranchPlan,ExperienceRevisionBinding
from .experience_codec import (HistoricalExperience,encode_experience,
    decode_experience_history,MAX_HISTORY_BYTES,MAX_HISTORY_EVENTS)

SCHEMA='livecue.experience-branch.v1'
MAX_BRANCH_BYTES=MAX_HISTORY_BYTES+65536


class BranchCodecError(ValueError):
    def __init__(self):super().__init__('invalid_experience_branch_payload')


@dataclass(frozen=True)
class ArchivedRevisionBinding:
    experience_id: str
    source_revision: int
    source_event_sequence: int
    source_record_sha256: str
    historical_live_base_revision: int


@dataclass(frozen=True)
class ArchivedExperienceBranch:
    writer_namespace: str
    source_generation: int
    source_history_sha256: str
    seed_event_count: int
    history: tuple[HistoricalExperience,...] = field(repr=False)
    bindings: tuple[ArchivedRevisionBinding,...] = field(repr=False)
    event_origins: tuple[tuple[int,int|None],...]


def _json(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode('utf-8')


def _pairs(pairs):
    result={}
    for key,value in pairs:
        if key in result:raise BranchCodecError()
        result[key]=value
    return result


def _keys(value,keys):
    if type(value) is not dict or set(value)!=set(keys):raise BranchCodecError()


def _positive(value,maximum=2**63-1):
    if type(value) is not int or not 0<value<=maximum:raise BranchCodecError()


def _sha(value):
    if type(value) is not str or not re.fullmatch('[0-9a-f]{64}',value):raise BranchCodecError()


def _source_record(h,source_sequence):
    snapshot=replace(h.snapshot,confirmed=h.historically_confirmed,
        confirmation_revision=h.historical_confirmation_revision)
    return encode_experience(snapshot,event_sequence=source_sequence)


def _validate(body):
    _keys(body,('schema','writer_namespace','source_generation','source_history_sha256',
        'seed_event_count','history','bindings','event_origins'))
    if (body['schema']!=SCHEMA or type(body['writer_namespace']) is not str
            or not re.fullmatch('[0-9a-f]{32}',body['writer_namespace'])):raise BranchCodecError()
    _positive(body['source_generation'],2**63-2);_sha(body['source_history_sha256'])
    history=decode_experience_history(_json(body['history']))
    _positive(body['seed_event_count'],len(history))
    seed=history[:body['seed_event_count']]
    if type(body['bindings']) is not list or not 1<=len(body['bindings'])<=4:raise BranchCodecError()
    bindings=[];ids=set()
    for item in body['bindings']:
        _keys(item,('experience_id','source_revision','source_event_sequence','source_record_sha256','live_base_revision'))
        if not identifier(item['experience_id'],64) or item['experience_id'] in ids:raise BranchCodecError()
        _positive(item['source_revision']);_positive(item['source_event_sequence'],MAX_HISTORY_EVENTS)
        _positive(item['live_base_revision']);_sha(item['source_record_sha256'])
        ids.add(item['experience_id'])
        bindings.append(ArchivedRevisionBinding(item['experience_id'],item['source_revision'],
            item['source_event_sequence'],item['source_record_sha256'],item['live_base_revision']))
    if {h.snapshot.experience_id for h in history}!=ids:raise BranchCodecError()
    if type(body['event_origins']) is not list or len(body['event_origins'])!=len(seed):raise BranchCodecError()
    origins=[];last_source={};last_source_sequence=0;reset_ids=[];reset_phase=False
    for index,(h,item) in enumerate(zip(seed,body['event_origins']),1):
        _keys(item,('branch_sequence','source_sequence'))
        _positive(item['branch_sequence'],len(seed))
        if item['branch_sequence']!=index:raise BranchCodecError()
        sequence=item['source_sequence'];experience_id=h.snapshot.experience_id
        if sequence is None:
            reset_phase=True;old=last_source.get(experience_id)
            if (old is None or not old[0].historically_confirmed or experience_id in reset_ids
                    or h.snapshot!=old[0].snapshot or h.historically_confirmed
                    or h.historical_confirmation_revision is not None):raise BranchCodecError()
            reset_ids.append(experience_id)
        else:
            _positive(sequence,MAX_HISTORY_EVENTS)
            if reset_phase or sequence<=last_source_sequence:raise BranchCodecError()
            last_source_sequence=sequence;last_source[experience_id]=(h,sequence)
        origins.append((index,sequence))
    if set(last_source)!=ids:raise BranchCodecError()
    expected_resets=[]
    for binding in bindings:
        h,sequence=last_source[binding.experience_id]
        if sequence!=binding.source_event_sequence or h.snapshot.revision!=binding.source_revision:
            raise BranchCodecError()
        digest=hashlib.sha256(_source_record(h,sequence)).hexdigest()
        if not hmac.compare_digest(digest,binding.source_record_sha256):raise BranchCodecError()
        if h.historically_confirmed:expected_resets.append(binding.experience_id)
    if reset_ids!=expected_resets:raise BranchCodecError()
    seed_heads={h.snapshot.experience_id:h for h in seed}
    if any(h.historically_confirmed or h.historical_confirmation_revision is not None for h in seed_heads.values()):
        raise BranchCodecError()
    return ArchivedExperienceBranch(body['writer_namespace'],body['source_generation'],body['source_history_sha256'],
        len(seed),history,tuple(bindings),tuple(origins))


def encode_branch(plan,*,history_payload=None):
    """Encode creation seed or its valid appended history. This grants no write.

    A future writer still needs the original issued plan and current object,
    session, consent, cancellation and filesystem checks before committing.
    """
    try:
        if type(plan) is not ExperienceBranchPlan or type(plan.bindings) is not tuple or not 1<=len(plan.bindings)<=4:
            raise BranchCodecError()
        seed=decode_experience_history(plan.history_payload)
        history_payload=plan.history_payload if history_payload is None else history_payload
        history=decode_experience_history(history_payload)
        if history[:len(seed)]!=seed:raise BranchCodecError()
        if type(plan.event_origins) is not tuple or len(plan.event_origins)!=len(seed):raise BranchCodecError()
        origins=[]
        for item in plan.event_origins:
            if type(item) is not tuple or len(item)!=2:raise BranchCodecError()
            origins.append(dict(branch_sequence=item[0],source_sequence=item[1]))
        bindings=[];heads={h.snapshot.experience_id:h for h in seed}
        for binding in plan.bindings:
            if type(binding) is not ExperienceRevisionBinding:raise BranchCodecError()
            base=binding.live_base
            encode_experience(base,event_sequence=1)
            if (base.confirmed is not False or base.confirmation_revision is not None
                    or base.experience_id!=binding.experience_id or base.experience_id not in heads
                    or (base.text,base.facts,base.content_sha256)!=(heads[base.experience_id].snapshot.text,
                        heads[base.experience_id].snapshot.facts,heads[base.experience_id].snapshot.content_sha256)):
                raise BranchCodecError()
            bindings.append(dict(experience_id=binding.experience_id,source_revision=binding.source_revision,
                source_event_sequence=binding.source_event_sequence,source_record_sha256=binding.source_record_sha256,
                live_base_revision=base.revision))
        body=dict(schema=SCHEMA,writer_namespace=plan.writer_namespace,source_generation=plan.source_generation,
            source_history_sha256=plan.source_history_sha256,seed_event_count=len(seed),history=json.loads(history_payload),
            bindings=bindings,event_origins=origins)
        _validate(body)
        payload=_json(dict(body=body,sha256=hashlib.sha256(_json(body)).hexdigest()))
        if len(payload)>MAX_BRANCH_BYTES:raise BranchCodecError()
        return payload
    except Exception:raise BranchCodecError() from None


def decode_branch(payload):
    """Return inert historical metadata, never ExperienceRevisionBinding/Plan."""
    try:
        if type(payload) is not bytes or not 0<len(payload)<=MAX_BRANCH_BYTES:raise BranchCodecError()
        envelope=json.loads(payload.decode('utf-8'),object_pairs_hook=_pairs,
            parse_constant=lambda _:(_ for _ in ()).throw(BranchCodecError()))
        _keys(envelope,('body','sha256'));_sha(envelope['sha256'])
        if not hmac.compare_digest(envelope['sha256'],hashlib.sha256(_json(envelope['body'])).hexdigest()):
            raise BranchCodecError()
        return _validate(envelope['body'])
    except Exception:raise BranchCodecError() from None
