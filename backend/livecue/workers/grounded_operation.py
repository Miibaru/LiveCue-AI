"""Bounded pure operation prepared for a future fixed child IPC message.

This module does not start a process, call a model or grant session permission.
"""
from dataclasses import asdict, fields, replace
import json
from ..domain.generation_contract import (
    Request,Source,Fact,prepare,provider_payload,validate_output,valid_request)
from ..providers.synthetic_grounded import SyntheticGroundedProvider

MAX_REQUEST_BYTES=32768
MAX_RESPONSE_BYTES=16384
MAX_DEPTH=8
SCHEMA='livecue-synthetic-grounded-v1'


class GroundedOperationDenied(ValueError):
    def __init__(self):super().__init__('synthetic_grounded_operation_unavailable')


def _selected(request):
    if type(request) is not Request or not valid_request(request):raise GroundedOperationDenied()
    early,sources=prepare(request)
    if early is not None:raise GroundedOperationDenied()
    return sources


def _sanitized(request):
    sources=[]
    for source in _selected(request):
        if source.kind=='experience':
            # Preserve fact offsets while replacing all non-fact characters.
            # Free-form notes and unselected experience never enter this wire.
            text=[' ']*len(source.text)
            for fact in source.facts:text[fact.start:fact.end]=source.text[fact.start:fact.end]
            source=replace(source,text=''.join(text))
        sources.append(source)
    result=replace(request,sources=tuple(sources))
    _selected(result)
    return result


def _pairs(items):
    result={}
    for key,value in items:
        if key in result:raise GroundedOperationDenied()
        result[key]=value
    return result


def _invalid(value):raise GroundedOperationDenied()


def _integer(value):
    if len(value)>19:raise GroundedOperationDenied()
    return int(value)


def _json(raw,limit):
    if type(raw) is not bytes or not 1<=len(raw)<=limit:raise GroundedOperationDenied()
    text=raw.decode('utf-8','strict');depth=0;quoted=escaped=False
    for char in text:
        if quoted:
            if escaped:escaped=False
            elif char==chr(92):escaped=True
            elif char=='"':quoted=False
        elif char=='"':quoted=True
        elif char in '{[':
            depth+=1
            if depth>MAX_DEPTH:raise GroundedOperationDenied()
        elif char in '}]':depth-=1
    return json.loads(text,object_pairs_hook=_pairs,parse_int=_integer,
                      parse_float=_invalid,parse_constant=_invalid)


def _row(value,kind):
    if type(value) is not dict or set(value)!={f.name for f in fields(kind)}:
        raise GroundedOperationDenied()
    return dict(value)


def _sequence(value):
    if type(value) is not list:raise GroundedOperationDenied()
    return tuple(value)


def encode_request(request):
    try:
        safe=_sanitized(request)
        raw=json.dumps({'schema':SCHEMA,'request':asdict(safe)},ensure_ascii=False,
            sort_keys=True,separators=(',',':'),allow_nan=False).encode('utf-8')
        if len(raw)>MAX_REQUEST_BYTES:raise GroundedOperationDenied()
        return raw
    except Exception:raise GroundedOperationDenied() from None


def decode_request(raw):
    try:
        packet=_json(raw,MAX_REQUEST_BYTES)
        if type(packet) is not dict or set(packet)!={'schema','request'} or packet['schema']!=SCHEMA:
            raise GroundedOperationDenied()
        row=_row(packet['request'],Request);sources=[]
        for value in _sequence(row['sources']):
            item=_row(value,Source);facts=[]
            for value in _sequence(item['facts']):
                fact=_row(value,Fact);fact['tags']=_sequence(fact['tags']);facts.append(Fact(**fact))
            item['facts']=tuple(facts);sources.append(Source(**item))
        row['sources']=tuple(sources)
        for key in ('selected_experience_ids','required_tags'):row[key]=_sequence(row[key])
        request=Request(**row)
        _selected(request)
        # Reject non-fact text/unselected or ineligible sources even if a sender
        # bypassed encode_request. Canonical bytes make one representation.
        if encode_request(request)!=raw:raise GroundedOperationDenied()
        return request
    except Exception:raise GroundedOperationDenied() from None


def validate_response(request,raw):
    try:
        sources=_selected(request)
        _json(raw,MAX_RESPONSE_BYTES)  # bounded depth, duplicate keys and numbers
        outcome=validate_output(request,sources,raw.decode('utf-8','strict'))
        if outcome.status!='draft':raise GroundedOperationDenied()
        return outcome
    except Exception:raise GroundedOperationDenied() from None


def execute(raw):
    try:
        request=decode_request(raw)
        sources=_selected(request)
        data=json.loads(provider_payload(request,sources))
        response=SyntheticGroundedProvider._render(data).encode('utf-8')
        validate_response(request,response)
        return response
    except Exception:raise GroundedOperationDenied() from None
