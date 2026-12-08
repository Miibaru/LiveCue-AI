"""Trusted simulation bridge to unchanged v2; never calls a provider itself."""

import json

from backend.livecue.application.material_presentation import (ReferenceUse,ValidatedPresentation,transcript_source_id,reference_locator)
from ..domain.generation_contract import Request,Source,prepare,provider_payload,validate_output,valid_request,strict_json
from ..domain.number_guard import bounded_quote


def request_for(ticket):
    sources=[]
    for event in ticket.transcripts:
        time=f'samples:{event.start_sample}-{event.end_sample}' if event.start_sample is not None else 'time:unavailable'
        sources.append(Source(transcript_source_id(event.segment_id),event.revision,'transcript',
                              f'segment:{event.segment_id};{time}',bounded_quote(event.text,300) if ticket.local_context else event.text,final=True))
    for ref in ticket.references:
        c=ref.citation
        locator=reference_locator(ref)
        sources.append(Source(ref.source_id,c.revision,'reference',locator,c.quote))
    i=ticket.identity
    request=Request(i.request_id,i.session_id,i.config_revision,i.context_revision,'presentation',
                    ticket.instruction,tuple(sources),difficulty=ticket.difficulty)
    if not valid_request(request):raise ValueError('Invalid trusted presentation snapshot')
    early,sources=prepare(request)
    if early:raise ValueError('Confirmed speech required')
    return request,sources


def encode(ticket):
    request,sources=request_for(ticket)
    return provider_payload(request,sources)


def validate(ticket,raw):
    value=strict_json(raw);conflict=False
    if type(value) is dict and type(value.get('contract_version')) is int and value['contract_version']==3:
        if value.get('possible_policy_conflict') is not True:raise ValueError('Invalid policy conflict marker')
        conflict=True;value=dict(value);value.pop('possible_policy_conflict');value['contract_version']=2
        raw=json.dumps(value,ensure_ascii=False)
    request,sources=request_for(ticket);outcome=validate_output(request,sources,raw)
    if outcome.status!='draft':raise ValueError('Not a grounded review draft')
    if conflict:outcome.card.update(contract_version=3,possible_policy_conflict=True)
    refs={r.source_id:r.citation for r in ticket.references};uses=[]
    for item in outcome.card['reference_evidence']:
        bound=refs[item['source_id']];quote=item['quote'];offset=bound.quote.find(quote)
        # A substring-only model response cannot choose among repeated locations.
        if offset<0 or bound.quote.find(quote,offset+1)>=0:raise ValueError('Ambiguous reference quote')
        uses.append(ReferenceUse(item['source_id'],bound.start+offset,bound.start+offset+len(quote),quote))
    speech=tuple(dict.fromkeys(item['source_id'] for item in outcome.card['transcript_evidence']))
    body=json.dumps(outcome.card,ensure_ascii=False,allow_nan=False,separators=(',',':'))
    return ValidatedPresentation(body,speech,tuple(uses))
