"""Trusted composition bridge to the unchanged v2 validator, no provider calls."""

import json

from backend.livecue.application.session_archive import ValidatedDraft
from backend.livecue.storage.session_content import EvidenceRef
from llm_contract import prepare, valid_request, validate_output


def validator_for(request):
    if not valid_request(request):raise ValueError('Invalid trusted request snapshot')
    early, sources = prepare(request)
    if early:raise ValueError('Request has insufficient confirmed grounding')
    catalog = {s.source_id: s for s in sources}

    def validate(identity, raw):
        if (identity.session_id, identity.config_revision, identity.context_revision, identity.request_id) != (
                request.session_id, request.config_revision, request.context_revision, request.request_id):
            raise ValueError('Stale request')
        outcome = validate_output(request, sources, raw)
        if outcome.status != 'draft':raise ValueError('Not an accepted review draft')
        card = outcome.card
        ids = {v['source_id'] for key in ['transcript_evidence', 'reference_evidence'] for v in card.get(key, [])}
        ids.update(v['experience_id'] for v in card.get('experiences', []))
        refs = tuple(EvidenceRef(key, catalog[key].revision, catalog[key].kind) for key in sorted(ids))
        return ValidatedDraft(json.dumps(card, ensure_ascii=False, allow_nan=False, separators=(',', ':')), refs)

    return validate
