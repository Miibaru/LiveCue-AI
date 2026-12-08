"""Strict inert JSON control/subscription codec; no authentication or execution."""
from dataclasses import dataclass,field,asdict
from enum import StrEnum
import json
import re

from .device_messages import DeviceMessage,DeviceMessageKind
from ..application.engine_session import SessionControl
from ..domain.engines import STTSettings,STTEngine,LLMSettings,LLMEngine,identifier

MAX_WIRE_BYTES=16384
MAX_DEPTH=6
MAX_NODES=128
ACTIONS={'session.resume':SessionControl.RESUME,'session.pause':SessionControl.PAUSE,'session.stop':SessionControl.STOP,
         'stt.set':SessionControl.SET_STT,'llm.set':SessionControl.SET_LLM}


class DeviceJSONError(ValueError):
    def __init__(self):super().__init__('invalid_device_json')


class ResultTopic(StrEnum):
    SESSION='session.state'
    QUESTION='question.result'
    INTERVIEW='interview.suggestion'


@dataclass(frozen=True)
class ControlRevision:
    config_revision:int
    context_revision:int
    epoch:int


@dataclass(frozen=True)
class RemoteControl:
    action:SessionControl
    expected:ControlRevision
    settings:STTSettings|LLMSettings|None=field(default=None,repr=False)


@dataclass(frozen=True)
class ResultSubscription:
    topics:tuple[ResultTopic,...]
    session_state_version:int|None=field(default=None,repr=False)


@dataclass(frozen=True)
class DecodedDeviceJSON:
    message:DeviceMessage=field(repr=False)
    control:RemoteControl|None=field(default=None,repr=False)
    subscription:ResultSubscription|None=field(default=None,repr=False)


def _json(value):return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode('utf-8')
def _keys(value,keys):
    if type(value) is not dict or set(value)!=set(keys):raise DeviceJSONError()
def _positive(value):
    if type(value) is not int or not 1<=value<=2**63-1:raise DeviceJSONError()
def _pairs(pairs):
    result={}
    for key,value in pairs:
        if key in result:raise DeviceJSONError()
        result[key]=value
    return result
def _integer(value):
    if len(value)>20:raise DeviceJSONError()
    number=int(value)
    if not -2**63<=number<=2**63-1:raise DeviceJSONError()
    return number
def _forbidden(value):raise DeviceJSONError()


def _settings_dict(settings):
    if type(settings) not in (STTSettings,LLMSettings):raise DeviceJSONError()
    return {**asdict(settings),'provider':settings.provider.value}


def _depth(text):
    depth=0;quoted=False;escaped=False
    for char in text:
        if quoted:
            if escaped:escaped=False
            elif char=='\\':escaped=True
            elif char=='"':quoted=False
        elif char=='"':quoted=True
        elif char in '[{':
            depth+=1
            if depth>MAX_DEPTH:raise DeviceJSONError()
        elif char in ']}':
            depth-=1
            if depth<0:raise DeviceJSONError()


def _tree(value,counter):
    counter[0]+=1
    if counter[0]>MAX_NODES:raise DeviceJSONError()
    if type(value) is str:
        if len(value)>256:raise DeviceJSONError()
        value.encode('utf-8')  # Reject unpaired Unicode surrogates.
    elif type(value) is dict:
        for key,item in value.items():_tree(key,counter);_tree(item,counter)
    elif type(value) is list:
        for item in value:_tree(item,counter)


def _payload(kind,body):
    if kind is DeviceMessageKind.CONTROL:
        if type(body) is not dict or type(body.get('action')) is not str or body['action'] not in ACTIONS:raise DeviceJSONError()
        action=ACTIONS[body['action']];setting=action in (SessionControl.SET_STT,SessionControl.SET_LLM)
        _keys(body,('action','expected','settings') if setting else ('action','expected'))
        expected=body['expected'];_keys(expected,('config_revision','context_revision','epoch'))
        for value in expected.values():_positive(value)
        settings=None
        if setting:
            row=body['settings'];_keys(row,('provider','model','revision','device'))
            if not all(type(v) is str for v in row.values()):raise DeviceJSONError()
            constructor,provider=(STTSettings,STTEngine) if action is SessionControl.SET_STT else (LLMSettings,LLMEngine)
            settings=constructor(**{**row,'provider':provider(row['provider'])})
        control=RemoteControl(action,ControlRevision(**expected),settings)
        canonical={'action':body['action'],'expected':asdict(control.expected)}
        if settings is not None:canonical['settings']=_settings_dict(settings)
        return control,None,canonical
    if kind is DeviceMessageKind.RESULTS:
        choice=type(body) is dict and 'session_state_version' in body
        _keys(body,('events','session_state_version') if choice else ('events',));events=body['events']
        if (type(events) is not list or not 1<=len(events)<=3 or not all(type(e) is str for e in events)
                or len(set(events))!=len(events)):raise DeviceJSONError()
        topics=tuple(sorted((ResultTopic(e) for e in events),key=lambda e:e.value))
        version=body['session_state_version'] if choice else None
        if choice and (topics!=(ResultTopic.SESSION,) or type(version) is not int or not -2**63<=version<=2**63-1):raise DeviceJSONError()
        canonical={'events':[t.value for t in topics]}
        if choice:canonical['session_state_version']=version
        return None,ResultSubscription(topics,version),canonical
    raise DeviceJSONError()  # Audio requires a future binary codec.


def decode_device_json(data):
    try:
        if type(data) is not bytes or not 0<len(data)<=MAX_WIRE_BYTES:raise DeviceJSONError()
        text=data.decode('utf-8');_depth(text)
        body=json.loads(text,object_pairs_hook=_pairs,parse_constant=_forbidden,parse_float=_forbidden,parse_int=_integer)
        _tree(body,[0]);_keys(body,('protocol_version','type','connection_id','session_id','request_id','sequence','payload'))
        if type(body['protocol_version']) is not int or body['protocol_version']!=1:raise DeviceJSONError()
        if (type(body['connection_id']) is not str or re.fullmatch('[0-9a-f]{32}',body['connection_id']) is None
                or not identifier(body['session_id'],64) or not identifier(body['request_id'],64)
                or type(body['type']) is not str):raise DeviceJSONError()
        _positive(body['sequence']);kind=DeviceMessageKind(body['type'])
        control,subscription,payload=_payload(kind,body['payload'])
        message=DeviceMessage(body['connection_id'],body['session_id'],body['request_id'],body['sequence'],kind,_json(payload))
        return DecodedDeviceJSON(message,control,subscription)
    except Exception:raise DeviceJSONError() from None


def encode_device_json(frame):
    try:
        if type(frame) is not DecodedDeviceJSON or type(frame.message) is not DeviceMessage:raise DeviceJSONError()
        message=frame.message
        if message.kind is DeviceMessageKind.CONTROL:
            if type(frame.control) is not RemoteControl or frame.subscription is not None:raise DeviceJSONError()
            action=next(name for name,value in ACTIONS.items() if value is frame.control.action)
            payload={'action':action,'expected':asdict(frame.control.expected)}
            if frame.control.settings is not None:payload['settings']=_settings_dict(frame.control.settings)
        elif message.kind is DeviceMessageKind.RESULTS:
            if type(frame.subscription) is not ResultSubscription or frame.control is not None:raise DeviceJSONError()
            payload={'events':[topic.value for topic in frame.subscription.topics]}
            if frame.subscription.session_state_version is not None:payload['session_state_version']=frame.subscription.session_state_version
        else:raise DeviceJSONError()
        _,_,canonical=_payload(message.kind,payload)
        if message.payload!=_json(canonical):raise DeviceJSONError()
        encoded=_json(dict(protocol_version=1,type=message.kind.value,connection_id=message.connection_id,session_id=message.session_id,
            request_id=message.request_id,sequence=message.sequence,payload=canonical))
        if decode_device_json(encoded)!=frame:raise DeviceJSONError()
        return encoded
    except Exception:raise DeviceJSONError() from None
