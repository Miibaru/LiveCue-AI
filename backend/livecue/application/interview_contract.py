"""Trusted interview bridge to unchanged v2, no provider calls or free-form facts."""

import json

from backend.livecue.application.experience_interview import FactUse,InterviewClarify,ValidatedInterview
from ..domain.generation_contract import Fact,Request,Source,prepare,provider_payload,validate_output,valid_request


def request_for(ticket):
    sources=tuple(Source(s.experience_id,s.revision,'experience',f'experience:{s.experience_id};sha256:{s.content_sha256}',
        s.text,user_confirmed=s.confirmed,facts=tuple(Fact(f.fact_id,f.section.value,f.start,f.end,f.tags) for f in s.facts))
        for s in ticket.selection.experiences)
    i=ticket.identity
    request=Request(i.request_id,i.session_id,i.config_revision,i.context_revision,'interview',ticket.question.text,sources,
        question_confirmed=ticket.question.confirmed,selection_confirmed=True,
        selected_experience_ids=tuple(s.source_id for s in sources),required_tags=ticket.required_tags)
    if not valid_request(request):raise ValueError('Invalid trusted interview snapshot')
    early,sources=prepare(request)
    if early:raise ValueError('Confirmed selected facts required')
    return request,sources


def encode(ticket):
    request,sources=request_for(ticket);return provider_payload(request,sources)


def validate(ticket,raw):
    request,sources=request_for(ticket);outcome=validate_output(request,sources,raw,allow_selected_subset=ticket.local_fact_order)
    if outcome.status=='clarify':raise InterviewClarify('missing_experience_facts')
    if outcome.status!='draft':raise ValueError('Invalid interview direction')
    catalog={s.experience_id:s for s in ticket.selection.experiences};uses=[]
    for group in outcome.card['experiences']:
        source=catalog[group['experience_id']];facts={f.fact_id:f for f in source.facts}
        for item in group['items']:
            fact=facts[item['fact_id']]
            uses.append(FactUse(source.experience_id,source.revision,fact.fact_id,fact.section,fact.start,fact.end,item['text']))
    return ValidatedInterview(json.dumps(outcome.card,ensure_ascii=False,allow_nan=False,separators=(',',':')),tuple(uses))
