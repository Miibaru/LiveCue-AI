"""Single-owner TLS/WebSocket control adapter without socket or scheduling IO.

Caller provisions immutable server certificate/key paths and pumps bounded
ciphertext. No listener, OS key store or automatic credential enrollment exists.
Only an owned binding created from decrypted HTTP authentication can reach ASGI.
"""
from collections import deque
from dataclasses import dataclass, field
import hashlib
import logging
import math
from pathlib import Path
import re
import ssl
import time

from websockets.frames import Frame, OP_BINARY, OP_TEXT, OP_CONT, OP_CLOSE, OP_PONG
from websockets.http11 import Request
from websockets.server import ServerProtocol

from ..application.api_control_worker import APIControlWorker
from ..application.remote_control import OfflineControlDispatcher
from ..security.device_messages import OfflineMessageGate
from ..security.pairing import PairingRegistry, DeviceScope
from ..security.tls_memory import _hostname


class TLSControlDenied(ValueError):
    def __init__(self):
        super().__init__('tls_control_unavailable')


@dataclass(frozen=True)
class ControlASGIBinding:
    worker: APIControlWorker = field(repr=False)


@dataclass(frozen=True)
class ServerTLSIdentity:
    context:ssl.SSLContext=field(repr=False)
    fingerprint:str


def load_server_identity(certificate,private_key,*,password=None):
    certificate,private_key=Path(certificate),Path(private_key)
    if certificate.stat().st_size>65536:raise TLSControlDenied()
    pem=certificate.read_text(encoding='ascii')
    leaf=pem[:pem.index('-----END CERTIFICATE-----')+25]
    fingerprint=hashlib.sha256(ssl.PEM_cert_to_DER_cert(leaf)).hexdigest()
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version=ssl.TLSVersion.TLSv1_2;context.maximum_version=ssl.TLSVersion.TLSv1_3
    context.keylog_filename=None;context.load_cert_chain(certificate,private_key,password=password)
    if certificate.read_text(encoding='ascii')!=pem:raise TLSControlDenied()
    return ServerTLSIdentity(context,fingerprint)


class TLSControlTransport:
    HTTP_LIMIT = 8192
    CHUNK_LIMIT = 65536
    BUFFER_LIMIT = 131072
    MESSAGE_LIMIT = 16384
    SEND_LIMIT = 65536  # PC -> phone card; inbound commands remain 16KiB.
    EVENT_LIMIT = 16
    EVENT_BYTES = 65536
    SUBPROTOCOL = 'livecue.control.v1'

    def __init__(self, registry, dispatcher, *, certificate, private_key, hostname,
                 port=8765, enabled=False, user_confirmed=False, clock=time.monotonic,mobile_pipeline=None,pairing_inbox=None,server_identity=None,
                 session_state_v2=False,cloud_transfer=None,publication=None):
        self._state = 'initializing'
        self._worker = self._gate = self._binding = None
        self._native = self._incoming = self._outgoing = self._context = None
        self._protocol = self._response = None
        self._events = deque()
        self._event_bytes = 0
        self._http = bytearray()
        self._fragment = bytearray()
        self._fragment_kind = None
        self._disconnect_sent = False
        self._taken = False
        self._close_wire=None;self.close_frame_prepared=False
        if (enabled is not True or user_confirmed is not True or
                type(registry) is not PairingRegistry or
                type(dispatcher) is not OfflineControlDispatcher or
                dispatcher._registry is not registry or not callable(clock) or
                type(port) is not int or not 1 <= port <= 65535 or type(session_state_v2) is not bool
                or session_state_v2 and not callable(cloud_transfer)):
            raise TLSControlDenied()
        self._registry, self._dispatcher, self._clock = registry, dispatcher, clock
        self._session_state_v2=session_state_v2;self._cloud_transfer=cloud_transfer;self._state_publication=publication
        if mobile_pipeline is not None:
            from ..application.mobile_probe_pipeline import MobileProbePipeline
            from ..application.mobile_local_pipeline import MobileLocalPipeline
            if type(mobile_pipeline) not in (MobileProbePipeline,MobileLocalPipeline) or mobile_pipeline.session is not dispatcher._session:
                raise TLSControlDenied()
        self._mobile_pipeline=mobile_pipeline
        if pairing_inbox is not None:
            from ..security.network_pairing import PairingInbox
            if type(pairing_inbox) is not PairingInbox or pairing_inbox.registry is not registry:raise TLSControlDenied()
        self._pairing_inbox=pairing_inbox;self._pairing_exchange=None
        try:
            self._hostname = _hostname(hostname)
            self._authority = ('['+self._hostname+']' if ':' in self._hostname else self._hostname)
            if port != 443:
                self._authority += ':'+str(port)
            self._started = self._now()
            self._deadline = self._started + 3.0
            self._steps = self._handshake_bytes = 0
            identity=load_server_identity(certificate,private_key) if server_identity is None else server_identity
            if type(identity) is not ServerTLSIdentity:raise TLSControlDenied()
            context=identity.context;self._fingerprint=identity.fingerprint;self._context=context
            self._last_ping=self._now();self._ping_pending=None;self._ping_at=None
            self._incoming, self._outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
            self._native = context.wrap_bio(self._incoming, self._outgoing, server_side=True)
            quiet = logging.Logger('livecue.silent.websocket')
            quiet.disabled = True
            self._protocol = ServerProtocol(origins=[None], extensions=[],
                subprotocols=[self.SUBPROTOCOL]+(['livecue.pair.v1'] if pairing_inbox is not None else []), max_size=self.MESSAGE_LIMIT, logger=quiet)
            self._state = 'tls'
        except Exception:
            self._deny()

    @property
    def state(self):
        return self._state

    def _now(self):
        value = self._clock()
        if (type(value) not in (int, float) or not math.isfinite(value) or
                value < getattr(self, '_last_clock', 0)):
            raise TLSControlDenied()
        self._last_clock = value
        return value

    def _check(self):
        try:
            if self._state not in ('tls', 'http', 'ready', 'open', 'closing','pairing'):
                raise TLSControlDenied()
            if self._state in ('tls', 'http', 'ready') and self._now() >= self._deadline:
                raise TLSControlDenied()
            if (self._native.context is not self._context or
                    self._context.minimum_version != ssl.TLSVersion.TLSv1_2 or
                    self._context.maximum_version != ssl.TLSVersion.TLSv1_3 or
                    self._context.keylog_filename is not None):
                raise TLSControlDenied()
        except Exception:
            self._deny()

    def _clear(self, state):
        self._state = state
        if self._pairing_exchange is not None:self._pairing_exchange.close()
        if self._worker is not None:
            self._worker.close()
        if self._gate is not None and (self._worker is None or not self._worker.metadata()['started']):
            self._gate.close()
        self._http.clear(); self._fragment.clear()
        self._fragment_kind = None
        self._events.clear(); self._event_bytes = 0
        self._protocol = self._response = None
        self._native = self._incoming = self._outgoing = self._context = None
        if self._binding is not None and not self._disconnect_sent:
            self._events.append({'type':'websocket.disconnect', 'code':1008})

    def _deny(self):
        self.prepare_close(1008)
        self._clear('failed')
        raise TLSControlDenied() from None

    def prepare_close(self,code=1008):
        """Best effort only; caller still owns flushing and closing its writer."""
        if self._close_wire is not None:return self.close_frame_prepared
        self._close_wire=b''
        try:
            if self._state not in ('open','closing','pairing') or self._native is None:return False
            if self._protocol.close_sent is None:
                self._protocol.send_close(code,'')
            chunks=self._protocol.data_to_send()
            if self._outgoing.pending+sum(map(len,chunks))+1024>self.BUFFER_LIMIT:return False
            for chunk in chunks:
                if chunk and self._native.write(chunk)!=len(chunk):return False
            self._close_wire=self._outgoing.read(self.BUFFER_LIMIT)
            self.close_frame_prepared=True
        except Exception:return False
        return True

    def close(self):
        """Local cancellation, nonblocking worker stop; no physical erasure."""
        self._clear('closed')

    def _bounded(self):
        if self._incoming.pending > self.BUFFER_LIMIT or self._outgoing.pending > self.BUFFER_LIMIT:
            self._deny()

    def feed_ciphertext(self, data):
        self._check()
        if type(data) is not bytes or not 1 <= len(data) <= self.CHUNK_LIMIT:
            self._deny()
        if self._incoming.pending + len(data) > self.BUFFER_LIMIT:
            self._deny()
        if self._state == 'tls':
            self._handshake_bytes += len(data)
            if self._handshake_bytes > 262144:
                self._deny()
        self._incoming.write(data)

    def drain_ciphertext(self):
        if self._close_wire is not None:
            data=self._close_wire[:self.CHUNK_LIMIT];self._close_wire=self._close_wire[len(data):]
            return data
        self._check(); self._bounded()
        return self._outgoing.read(self.CHUNK_LIMIT)

    def step(self):
        for _ in range(8):
            if not self._step_once() or self._native is None:break

    def _step_once(self):
        self._check()
        if self._state in ('tls', 'http', 'ready'):
            self._steps += 1
            if self._steps > 64:
                self._deny()
        try:
            if self._state == 'tls':
                self._native.do_handshake()
                self._check()
                if self._native.version() not in ('TLSv1.2', 'TLSv1.3'):
                    self._deny()
                self._state = 'http'
            # One bounded plaintext chunk per pump; no unbounded receive loop.
            data = self._native.read(self.MESSAGE_LIMIT)
            if not data:
                self.close(); return
            if self._state == 'http':
                if len(self._http) + len(data) > self.HTTP_LIMIT:
                    self._deny()
                self._http.extend(data)
                end = self._http.find(b'\r\n\r\n')
                if end >= 0:
                    if end+4 != len(self._http):
                        self._deny()  # No pre-auth frame/HTTP pipelining.
                    self._protocol.receive_data(bytes(self._http))
                    self._http.clear()
                    events = self._protocol.events_received()
                    if len(events) != 1 or type(events[0]) is not Request:
                        self._deny()
                    self._authenticate(events[0])
            elif self._state == 'ready':
                self._deny()  # Wait for the ASGI authorization/accept.
            else:
                self._protocol.receive_data(data)
                for event in self._protocol.events_received():
                    self._frame(event)
                if self._protocol.parser_exc is not None:
                    self._deny()
                self._flush_websocket()
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
            self._bounded();return False
        except Exception:
            self._deny()
        self._bounded()
        return True

    def _authenticate(self, request):
        if request.path=='/v1/pair' and self._pairing_inbox is not None:
            allowed={'host','upgrade','connection','sec-websocket-key','sec-websocket-version','sec-websocket-protocol'}
            headers=request.headers
            if (not allowed<=set(headers) or set(headers)-allowed-{'user-agent','accept-encoding','sec-websocket-extensions'} or any(len(headers.get_all(n))!=1 for n in headers)
                    or headers['host']!=self._authority or headers['sec-websocket-protocol']!='livecue.pair.v1'):self._deny()
            if not self._pairing_inbox.has_window():self._deny()
            if 'sec-websocket-extensions' in headers:del headers['sec-websocket-extensions']
            response=self._protocol.accept(request)
            if response.status_code!=101 or self._protocol.handshake_exc is not None:self._deny()
            from ..security.network_pairing import PairingExchange
            self._pairing_exchange=PairingExchange(self._pairing_inbox,self._fingerprint)
            self._protocol.send_response(response);self._state='pairing';self._flush_websocket();return
        allowed = {'host', 'upgrade', 'connection', 'sec-websocket-key',
            'sec-websocket-version', 'sec-websocket-protocol', 'authorization',
            'x-livecue-token-id', 'x-livecue-device-id'}
        headers = request.headers
        if request.path != '/v1/control' or not allowed<=set(headers) or set(headers)-allowed-{'user-agent','accept-encoding','sec-websocket-extensions'}:
            self._deny()
        if any(len(headers.get_all(name)) != 1 for name in headers):
            self._deny()
        if headers['host'] != self._authority or headers['sec-websocket-protocol'] != self.SUBPROTOCOL:
            self._deny()
        authorization = headers['authorization']
        if re.fullmatch(r'Bearer [A-Za-z0-9_-]{43}', authorization) is None:
            self._deny()
        if 'sec-websocket-extensions' in headers:del headers['sec-websocket-extensions']
        response = self._protocol.accept(request)
        if response.status_code != 101 or self._protocol.handshake_exc is not None:
            self._deny()
        token = authorization[7:]
        token_id, device = headers['x-livecue-token-id'], headers['x-livecue-device-id']
        lease=None
        try:
            # CONTROL is required even if the grant contains only AUDIO/RESULTS.
            try:self._registry.check_access(token_id, token, device, DeviceScope.CONTROL, self._fingerprint)
            except Exception:
                if self._pairing_inbox is None:raise
                self._write_tls(b'HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                self._state='closing';return
            lease = self._registry.open_connection(token_id, token, device, self._fingerprint,
                replace_same_device=self._pairing_inbox is not None)
            try:
                self._gate = OfflineMessageGate(self._registry, lease, self._dispatcher._session_id,continuous_audio=self._pairing_inbox is not None)
            except Exception:
                self._registry.close_connection(lease)
                raise
            options={}
            if self._mobile_pipeline is not None:
                options=dict(mobile_pipeline=self._mobile_pipeline,
                    review_publication=self._mobile_pipeline.publisher(self._registry))
                if hasattr(self._mobile_pipeline,'state_publisher'):
                    options['publication']=self._mobile_pipeline.state_publisher(self._registry)
            if self._state_publication is not None:
                if 'publication' in options:raise TLSControlDenied()
                options['publication']=self._state_publication
            if self._session_state_v2:options.update(session_state_v2=True,cloud_transfer=self._cloud_transfer)
            self._worker = APIControlWorker(self._dispatcher, self._gate,**options)
            self._binding = ControlASGIBinding(self._worker)
            self._connection_id = lease.connection_id
            self._response = response
            self._state = 'ready'
        except Exception:
            if self._pairing_inbox is None:raise
            if self._gate is not None:self._gate.close()
            elif lease is not None:self._registry.close_connection(lease)
            self._write_tls(b'HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
            self._state='closing'
        finally:
            # Remove secrets from the Request retained inside the protocol parser.
            for name in ('authorization', 'x-livecue-token-id', 'x-livecue-device-id'):
                del headers[name]

    def take_binding(self):
        self._check()
        if self._state != 'ready' or self._taken:
            self._deny()
        self._taken = True
        self._events.append({'type':'websocket.connect'})
        return self._binding

    def _owns(self, binding):
        if type(binding) is not ControlASGIBinding or binding is not self._binding or not self._taken:
            self._deny()

    def asgi_scope(self, binding):
        self._check(); self._owns(binding)
        return {'type':'websocket', 'asgi':{'version':'3.0'}, 'scheme':'wss',
            'path':'/v1/control', 'raw_path':b'/v1/control', 'query_string':b'',
            'root_path':'', 'headers':[], 'subprotocols':[self.SUBPROTOCOL],
            'client':None, 'server':None,
            'extensions':{'livecue.control_capability':self._worker.capability}}

    def pop_asgi(self, binding):
        self._owns(binding)
        if not self._events:
            return None
        event = self._events.popleft()
        self._event_bytes -= len(event.get('bytes', b''))
        if event['type'] == 'websocket.disconnect':
            self._disconnect_sent = True
        return event

    def _enqueue(self, data):
        if len(self._events) >= self.EVENT_LIMIT or self._event_bytes + len(data) > self.EVENT_BYTES:
            self._deny()
        self._events.append({'type':'websocket.receive', 'bytes':data})
        self._event_bytes += len(data)

    def _frame(self, frame):
        if type(frame) is not Frame:
            self._deny()
        if frame.opcode in (OP_BINARY, OP_TEXT):
            self._fragment_kind = frame.opcode
            self._fragment = bytearray(frame.data)
        elif frame.opcode == OP_CONT:
            self._fragment.extend(frame.data)
        elif frame.opcode == OP_CLOSE:
            self._fragment.clear(); self._fragment_kind = None
            self._events.append({'type':'websocket.disconnect', 'code':1000})
            self._state = 'closing'
            return
        elif frame.opcode==OP_PONG:
            if frame.data==self._ping_pending:self._ping_pending=None;self._ping_at=None
            return
        else:
            return  # Protocol handles incoming ping automatically.
        if len(self._fragment) > (2048 if self._state=='pairing' else self.MESSAGE_LIMIT):
            self._deny()
        if frame.fin:
            if self._fragment_kind == OP_TEXT:
                self._fragment.decode('utf-8', errors='strict')
            if self._state=='pairing':
                self._pairing_exchange.submit(bytes(self._fragment))
            else:self._enqueue(bytes(self._fragment))
            self._fragment.clear(); self._fragment_kind = None

    def _write_tls(self, data):
        if self._outgoing.pending + len(data) + 1024 > self.BUFFER_LIMIT:
            self._deny()
        for offset in range(0, len(data), self.MESSAGE_LIMIT):
            part = data[offset:offset+self.MESSAGE_LIMIT]
            if self._native.write(part) != len(part):
                self._deny()
        self._bounded()

    async def finish_pairing(self,flush):
        if self._state!='pairing' or self._pairing_exchange is None:self._deny()
        import json
        result=await self._pairing_exchange.result(max(0,self._deadline-self._now()))
        self._protocol.send_text(json.dumps(result,separators=(',',':')).encode('utf-8'))
        self._flush_websocket();await flush()
        self._pairing_exchange.delivered=result['type']=='pairing.approved'
        self._protocol.send_close(1000,'');self._flush_websocket();await flush()

    def _flush_websocket(self):
        chunks = self._protocol.data_to_send()
        # An unmasked 64KiB server frame has a 10-byte WebSocket header.
        # CHUNK_LIMIT remains the ciphertext pump size, not the message size.
        if sum(map(len, chunks)) > self.SEND_LIMIT+10:
            self._deny()
        for data in chunks:
            if data:
                self._write_tls(data)

    def send_asgi(self, binding, message):
        self._check(); self._owns(binding)
        try:
            kind = message['type']
            if kind == 'websocket.accept' and self._state == 'ready':
                if message.get('subprotocol') not in (None, self.SUBPROTOCOL):
                    self._deny()
                if self._session_state_v2:
                    # Only the real ASGI worker accept can advertise support.
                    if not self._worker.state_v2_advertisement_ready():self._deny()
                    self._response.headers['X-LiveCue-Session-State-Versions']='1,2'
                self._protocol.send_response(self._response)
                self._response = None
                self._state = 'open'
                # Only after the real worker's ASGI authorization completes.
                import json
                self._protocol.send_text(json.dumps({'type':'connection.ready', 'protocol_version':1,
                    'connection_id':self._connection_id, 'session_id':self._dispatcher._session_id},
                    separators=(',', ':')).encode('utf-8'))
            elif kind == 'websocket.send' and self._state == 'open':
                data = message.get('bytes')
                text = data is None
                if data is None:
                    data = message['text'].encode('utf-8')
                if type(data) is not bytes or len(data) > self.SEND_LIMIT:
                    self._deny()
                if text:
                    self._protocol.send_text(data)
                else:
                    self._protocol.send_binary(data)
            elif kind == 'websocket.close':
                if self._state == 'ready':
                    if self._pairing_inbox is not None:
                        # Authority may expire between HTTP admission and the
                        # worker's final check, before the 101 was sent.
                        self._write_tls(b'HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                        self._state='closing';return
                    self._deny()
                self._protocol.send_close(message.get('code', 1000), '')
                self._state = 'closing'
            else:
                self._deny()
            self._flush_websocket()
        except Exception:
            self._deny()

    def heartbeat(self):
        self._check()
        if self._state!='open':return
        now=self._now()
        if self._ping_at is not None and now-self._ping_at>=30:raise TLSControlDenied()
        if self._ping_pending is None and now-self._last_ping>=15:
            import secrets
            self._ping_pending=secrets.token_bytes(8);self._ping_at=now;self._last_ping=now
            self._protocol.send_ping(self._ping_pending);self._flush_websocket()

    def transport_eof(self):
        self._deny()

    def metadata(self):
        return {'state':self._state, 'event_count':len(self._events), 'event_bytes':self._event_bytes,
            'worker_created':self._worker is not None, 'binding_taken':self._taken,
            'worker':None if self._worker is None else self._worker.metadata()}
