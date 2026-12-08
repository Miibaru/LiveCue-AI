"""Bounded historical experience records. No persistence or live permission restore."""
from dataclasses import dataclass, field, replace
import hashlib
import json

from ..domain.experiences import ExperienceLibrary, ExperienceSnapshot, RegisteredFact, STARSection

MAX_BYTES = 65536
SCHEMA = 'livecue.experience-history.v1'
HISTORY_SCHEMA = 'livecue.experience-history-set.v1'
MAX_HISTORY_EVENTS = 256
MAX_HISTORY_BYTES = 2 * 1024 * 1024


class ExperienceCodecError(ValueError):
    def __init__(self):
        super().__init__('invalid_experience_history_record')


@dataclass(frozen=True)
class HistoricalExperience:
    event_sequence: int
    snapshot: ExperienceSnapshot = field(repr=False)
    historically_confirmed: bool
    historical_confirmation_revision: int | None


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _keys(value, keys):
    if type(value) is not dict or set(value) != set(keys):
        raise ExperienceCodecError()


def _positive(value):
    if type(value) is not int or not 0 < value <= 2**63-1:
        raise ExperienceCodecError()


def _validate(body):
    _keys(body, ('schema', 'event_sequence', 'experience_id', 'revision', 'content_sha256', 'text', 'facts', 'confirmed', 'confirmation_revision'))
    if body['schema'] != SCHEMA:
        raise ExperienceCodecError()
    _positive(body['event_sequence']); _positive(body['revision'])
    if type(body['confirmed']) is not bool:
        raise ExperienceCodecError()
    confirmation = body['confirmation_revision']
    if body['confirmed']:
        _positive(confirmation)
    elif confirmation is not None:
        raise ExperienceCodecError()
    if type(body['facts']) is not list or len(body['facts']) > ExperienceLibrary.MAX_FACTS:
        raise ExperienceCodecError()
    facts = []
    for fact in body['facts']:
        _keys(fact, ('fact_id', 'section', 'start', 'end', 'tags'))
        if type(fact['tags']) is not list or type(fact['section']) is not str:
            raise ExperienceCodecError()
        facts.append(RegisteredFact(fact['fact_id'], STARSection(fact['section']), fact['start'], fact['end'], tuple(fact['tags'])))
    # Use the domain's public insertion validation in an isolated memory library.
    library = ExperienceLibrary()
    try:
        checked = library.put(body['experience_id'], body['text'], tuple(facts))
        if body['content_sha256'] != checked.content_sha256:
            raise ExperienceCodecError()
        if body['confirmed'] and not any(f.section is STARSection.ACTION for f in facts):
            raise ExperienceCodecError()
        snapshot = replace(checked, revision=body['revision'])  # deliberately unconfirmed
        return HistoricalExperience(body['event_sequence'], snapshot, body['confirmed'], confirmation)
    finally:
        library.close()


def encode_experience(snapshot, *, event_sequence):
    try:
        if type(snapshot) is not ExperienceSnapshot:
            raise ExperienceCodecError()
        # Validate native domain types before JSON conversion can hide an error
        # (e.g. list instead of tuple or an arbitrary object's .value property).
        ExperienceLibrary._facts(snapshot.text, snapshot.facts)
        body = dict(schema=SCHEMA, event_sequence=event_sequence, experience_id=snapshot.experience_id,
                    revision=snapshot.revision, content_sha256=snapshot.content_sha256, text=snapshot.text,
                    facts=[dict(fact_id=f.fact_id, section=f.section.value, start=f.start, end=f.end, tags=list(f.tags)) for f in snapshot.facts],
                    confirmed=snapshot.confirmed, confirmation_revision=snapshot.confirmation_revision)
        _validate(body)
        encoded = _json(dict(body=body, sha256=hashlib.sha256(_json(body)).hexdigest()))
        if len(encoded) > MAX_BYTES:
            raise ExperienceCodecError()
        return encoded
    except Exception:
        raise ExperienceCodecError() from None


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ExperienceCodecError()
        result[key] = value
    return result


def decode_experience(payload):
    try:
        if type(payload) is not bytes or not 0 < len(payload) <= MAX_BYTES:
            raise ExperienceCodecError()
        envelope = json.loads(payload.decode('utf-8'), object_pairs_hook=_pairs,
                              parse_constant=lambda _: (_ for _ in ()).throw(ExperienceCodecError()))
        _keys(envelope, ('body', 'sha256'))
        if envelope['sha256'] != hashlib.sha256(_json(envelope['body'])).hexdigest():
            raise ExperienceCodecError()
        return _validate(envelope['body'])
    except Exception:
        raise ExperienceCodecError() from None


def _validate_history(records):
    if type(records) is not tuple or not 0 < len(records) <= MAX_HISTORY_EVENTS:
        raise ExperienceCodecError()
    previous = {}
    decoded = []
    for sequence, payload in enumerate(records, 1):
        current = decode_experience(payload)
        if current.event_sequence != sequence:
            raise ExperienceCodecError()
        snapshot = current.snapshot
        old = previous.get(snapshot.experience_id)
        if old is not None:
            if snapshot.revision < old.snapshot.revision:
                raise ExperienceCodecError()
            if snapshot.revision == old.snapshot.revision:
                # Facts/tags have authority too; a text hash alone is insufficient.
                if snapshot != old.snapshot:
                    raise ExperienceCodecError()
                if (current.historically_confirmed, current.historical_confirmation_revision) == (old.historically_confirmed, old.historical_confirmation_revision):
                    raise ExperienceCodecError()
            elif current.historically_confirmed:
                # New content must appear unconfirmed before a confirmation event.
                raise ExperienceCodecError()
        previous[snapshot.experience_id] = current
        if len(previous) > ExperienceLibrary.MAX_EXPERIENCES:
            raise ExperienceCodecError()
        decoded.append(current)
    return tuple(decoded)


def encode_experience_history(records):
    """Encode a complete bounded log starting at event one; no partial export."""
    try:
        if (type(records) is not tuple or not 0 < len(records) <= MAX_HISTORY_EVENTS
                or sum(len(p) for p in records if type(p) is bytes) > MAX_HISTORY_BYTES):
            raise ExperienceCodecError()
        _validate_history(records)
        encoded = _json(dict(schema=HISTORY_SCHEMA, records=[json.loads(p) for p in records]))
        if len(encoded) > MAX_HISTORY_BYTES:
            raise ExperienceCodecError()
        return encoded
    except Exception:
        raise ExperienceCodecError() from None


def decode_experience_history(payload):
    """Historical snapshots are unconfirmed; never returns a selection token."""
    try:
        if type(payload) is not bytes or not 0 < len(payload) <= MAX_HISTORY_BYTES:
            raise ExperienceCodecError()
        body = json.loads(payload.decode('utf-8'), object_pairs_hook=_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ExperienceCodecError()))
        _keys(body, ('schema', 'records'))
        if body['schema'] != HISTORY_SCHEMA or type(body['records']) is not list or not 0 < len(body['records']) <= MAX_HISTORY_EVENTS:
            raise ExperienceCodecError()
        return _validate_history(tuple(_json(record) for record in body['records']))
    except Exception:
        raise ExperienceCodecError() from None
