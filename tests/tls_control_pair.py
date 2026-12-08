"""Synthetic TLS/WebSocket/ASGI pump, with no native socket event loop."""
import asyncio
import json
import logging
import time

from websockets.client import ClientProtocol
from websockets.frames import Frame, OP_BINARY, OP_TEXT
from websockets.uri import parse_uri

from backend.livecue.api.control_app import create_control_app
from backend.livecue.api.tls_control_transport import TLSControlTransport
from backend.livecue.application.engine_session import EngineSession, SimulationRegistry
from backend.livecue.application.remote_control import OfflineControlDispatcher
from backend.livecue.security.pairing import PairingRegistry, DeviceScope
from backend.livecue.security.tls_memory import PinnedMemoryTLSClient
import memory_asgi


class TLSControlPair:
    def __init__(self, pki, *, grant_pin=None, scopes=None, client_pin=None,
                 endpoint_clock=time.monotonic, certificate='server'):
        self.clock = [100.0]
        self.registry = PairingRegistry(clock=lambda:self.clock[0])
        self.registry.set_lan_permission(True, user_confirmed=True)
        scopes = frozenset({DeviceScope.CONTROL}) if scopes is None else scopes
        fingerprint = grant_pin or pki.fingerprint('server')
        offer = self.registry.open_window(fingerprint, scopes, user_confirmed=True)
        pending = self.registry.request_pairing(offer.offer_id, offer.challenge,
            'synthetic-android', scopes, fingerprint)
        self.credential = self.registry.approve(pending, user_confirmed=True, token_ttl=10)
        self.session = EngineSession('synthetic-session', SimulationRegistry())
        self.dispatcher = OfflineControlDispatcher(self.session, self.registry)
        self.endpoint = TLSControlTransport(self.registry, self.dispatcher,
            certificate=pki.directory/(certificate+'.pem'), private_key=pki.directory/(certificate+'.key'),
            hostname='livecue.synthetic.invalid', enabled=True, user_confirmed=True, clock=endpoint_clock)
        self.client = PinnedMemoryTLSClient(ca_pem=pki.pem('ca'), hostname='livecue.synthetic.invalid',
            pinned_sha256=client_pin or pki.fingerprint('server'))
        quiet = logging.Logger('synthetic.silent.client'); quiet.disabled = True
        self.ws = ClientProtocol(parse_uri('wss://livecue.synthetic.invalid:8765/v1/control'),
            subprotocols=[TLSControlTransport.SUBPROTOCOL], max_size=65536, logger=quiet)
        self.binding = None
        self.messages = []
        self.ciphertext_contains_token = False
        self.observed_response = False

    def transfer(self):
        while data := self.client.drain_ciphertext():
            self.ciphertext_contains_token |= self.credential.token.encode('ascii') in data
            self.endpoint.feed_ciphertext(data)
        while data := self.endpoint.drain_ciphertext():
            self.ciphertext_contains_token |= self.credential.token.encode('ascii') in data
            self.client.feed_ciphertext(data)

    def tls_handshake(self):
        for _ in range(32):
            self.client.handshake_step(); self.transfer()
            self.endpoint.step(); self.transfer()
            if self.client.state == 'verified' and self.endpoint.state == 'http':
                return
        raise AssertionError('Bounded synthetic TLS handshake not complete')

    def request_bytes(self, mutate=None):
        request = self.ws.connect()
        request.headers['Authorization'] = 'Bearer '+self.credential.token
        request.headers['X-LiveCue-Token-Id'] = self.credential.token_id
        request.headers['X-LiveCue-Device-Id'] = self.credential.device_id
        if mutate is not None:
            mutate(request)
        self.ws.send_request(request)
        return b''.join(self.ws.data_to_send())

    def send_plain(self, data):
        for offset in range(0,len(data),16384):
            self.client.write_plaintext(data[offset:offset+16384])
            self.transfer(); self.endpoint.step(); self.transfer()

    def authenticate(self, mutate=None):
        self.tls_handshake()
        self.send_plain(self.request_bytes(mutate))
        if self.endpoint.state != 'ready':
            raise AssertionError('TLS request not authenticated')
        self.binding = self.endpoint.take_binding()
        return self.binding

    def receive_client(self):
        for _ in range(16):
            data = self.client.read_plaintext()
            if data is None:
                break
            if not data:
                break
            self.ws.receive_data(data)
            for event in self.ws.events_received():
                if isinstance(event, Frame) and event.opcode in (OP_TEXT, OP_BINARY):
                    self.messages.append(json.loads(event.data))
                elif not isinstance(event, Frame):
                    self.observed_response = event.status_code == 101

    def client_send(self, data, *, text=False, fin=True):
        if text:
            self.ws.send_text(data, fin=fin)
        else:
            self.ws.send_binary(data, fin=fin)
        self.send_plain(b''.join(self.ws.data_to_send()))

    async def run_app(self, scenario):
        app = create_control_app(self.binding.worker, enabled=True, user_confirmed=True)
        life = await memory_asgi.startup(app)
        async def receive():
            while True:
                event = self.endpoint.pop_asgi(self.binding)
                if event is not None:
                    return event
                await asyncio.sleep(.001)
        async def send(message):
            self.endpoint.send_asgi(self.binding, message)
            self.transfer(); self.receive_client()
        task = asyncio.create_task(app(self.endpoint.asgi_scope(self.binding), receive, send))
        try:
            await scenario(self, task)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await memory_asgi.shutdown(life)

    async def until(self, predicate):
        deadline = time.monotonic()+3
        while not predicate():
            if time.monotonic() >= deadline:
                raise AssertionError('Bounded synthetic ASGI wait expired')
            await asyncio.sleep(.002)

    def wire(self, action='session.resume', *, sequence=1, request_id='synthetic-1', expected=None):
        hello = next(m for m in self.messages if m['type'] == 'connection.ready')
        state = expected or self.session.snapshot()
        return json.dumps({'protocol_version':1, 'type':'control.command',
            'connection_id':hello['connection_id'], 'session_id':hello['session_id'],
            'request_id':request_id, 'sequence':sequence,
            'payload':{'action':action, 'expected':{key:getattr(state,key)
                for key in ('config_revision','context_revision','epoch')}}}).encode()

    def close(self):
        self.endpoint.close()
        if self.binding is not None:
            if not self.binding.worker.wait_stopped(3):
                raise AssertionError('Worker cleanup not confirmed')
        self.client.close(); self.session.stop(); self.registry.close()
