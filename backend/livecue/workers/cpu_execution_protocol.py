"""Distinct fixed bootstrap purposes; no JSON activation flag or caller path."""
import struct
from .stt_protocol import MAX_REQUEST,encode_request,decode_request
from .whisper_cpu_fence import CPUProbeScope

PREFIXES={'actual':b'LCACTP1\0','dry':b'LCDRYP1\0'}

def bootstrap(kind,scope):
    if kind not in PREFIXES or type(scope) is not CPUProbeScope:raise ValueError('invalid_cpu_bootstrap')
    scope.__post_init__();raw=encode_request(scope.request)
    message=PREFIXES[kind]+bytes.fromhex(scope.source_sha256)+bytes.fromhex(scope.binding_sha256)+struct.pack('>I',len(raw))+raw
    if len(message)>MAX_REQUEST:raise ValueError('invalid_cpu_bootstrap')
    return message

def require_bootstrap(raw,kind,source_sha256,make_scope):
    if (type(raw) is not bytes or kind not in PREFIXES or not 76<len(raw)<=MAX_REQUEST
            or raw[:8]!=PREFIXES[kind] or raw[8:40]!=bytes.fromhex(source_sha256)
            or struct.unpack('>I',raw[72:76])[0]!=len(raw)-76):raise ValueError('invalid_cpu_bootstrap')
    scope=make_scope(decode_request(raw[76:]))
    if scope.source_sha256!=source_sha256 or bytes.fromhex(scope.binding_sha256)!=raw[40:72]:raise ValueError('invalid_cpu_bootstrap')
    return scope
