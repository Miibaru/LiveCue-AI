"""Same-PC LAN test client. Literal local binding precedes pinned TLS and secrets."""
import asyncio,json,logging,socket,ssl
from collections import deque
from pathlib import Path
from websockets.client import ClientProtocol
from websockets.frames import Frame,OP_TEXT,OP_BINARY,OP_CLOSE
from websockets.uri import parse_uri
from backend.livecue.security.lan_policy import private_ipv4
from backend.livecue.security.tls_memory import PinnedMemoryTLSClient
from backend.livecue.security.pairing_payload import parse
from scripts.mobile_loopback_support import fingerprint,LoopbackClient

def control_envelope(client,sequence,kind,payload):
    return json.dumps(dict(protocol_version=1,type=kind,connection_id=client.hello['connection_id'],session_id=client.hello['session_id'],
        request_id='pc-'+client.hello['connection_id']+'-'+str(sequence),sequence=sequence,payload=payload)).encode()

class LANClient(LoopbackClient):
    def __init__(self,host,port,certificate,credential=None,*,pair=False,pin=None,host_header=None):
        private_ipv4(host)
        if type(port) is not int or not 1<=port<=65535:raise ValueError('invalid_port')
        self.host=host;self.port=port;self.credential=credential;self.pair=pair;self.host_header=host_header;self.sent_auth=False
        self.tls=PinnedMemoryTLSClient(ca_pem=Path(certificate).read_text(encoding='ascii'),hostname=host,
            pinned_sha256=pin or fingerprint(certificate))
        quiet=logging.Logger('silent-local-lan-client');quiet.disabled=True
        self.ws=ClientProtocol(parse_uri('wss://'+host+':'+str(port)+('/v1/pair' if pair else '/v1/control')),
            subprotocols=['livecue.pair.v1' if pair else 'livecue.control.v1'],max_size=65536,logger=quiet)
        self.deliveries=deque(maxlen=4);self.reader=self.writer=None;self.messages=deque(maxlen=32);self.closed=False;self.read_timeout=3
    async def incoming(self):
        data=await asyncio.wait_for(self.reader.read(65536),self.read_timeout)
        if not data:raise ConnectionError('peer_closed')
        self.tls.feed_ciphertext(data)
    async def connect(self):
        # Binding the SAME literal private IP as source requires it to belong to
        # this PC. A neighbouring host cannot pass this OS check before connect.
        self.reader,self.writer=await asyncio.open_connection(self.host,self.port,family=socket.AF_INET,local_addr=(self.host,0))
        try:
            while True:
                verified=self.tls.handshake_step();await self.flush()
                if verified:break
                await self.incoming()
            request=self.ws.connect()
            if self.host_header is not None:del request.headers['Host'];request.headers['Host']=self.host_header
            if not self.pair:
                request.headers['Authorization']='Bearer '+self.credential.token
                request.headers['X-LiveCue-Token-Id']=self.credential.token_id
                request.headers['X-LiveCue-Device-Id']=self.credential.device_id;self.sent_auth=True
            self.ws.send_request(request);await self.send_plain(b''.join(self.ws.data_to_send()))
            if not self.pair:
                self.read_timeout=20;self.hello=await self.until(lambda m:m.get('type')=='connection.ready')
            else:
                for _ in range(32):
                    data=self.tls.read_plaintext()
                    if data is None:await self.incoming();continue
                    if not data:raise ConnectionError('tls_closed')
                    self.ws.receive_data(data)
                    responses=self.ws.events_received()
                    if any(getattr(event,'status_code',None)==101 for event in responses):break
                else:raise TimeoutError('pairing_upgrade_limit')
                self.read_timeout=125
            return self
        except BaseException:await self.close();raise
    async def until(self,predicate):
        for _ in range(1024):
            while self.messages:
                message=self.messages.popleft()
                if message.get('type')=='review.delivery':self.deliveries.append(message)
                if predicate(message):return message
            while (data:=self.tls.read_plaintext()) is not None:
                if not data:raise ConnectionError('tls_closed')
                self.ws.receive_data(data)
                for event in self.ws.events_received():
                    if isinstance(event,Frame) and event.opcode in (OP_TEXT,OP_BINARY):self.messages.append(json.loads(event.data))
                    elif isinstance(event,Frame) and event.opcode==OP_CLOSE:self.closed=True
                # Server pings are answered by websockets; flush the automatic pong.
                outgoing=b''.join(self.ws.data_to_send())
                if outgoing:await self.send_plain(outgoing)
                if self.closed and not self.messages:raise ConnectionError('websocket_closed')
            if not self.messages:await self.incoming()
        raise TimeoutError('probe_message_limit')

    async def claim(self,qr,*,device_id='pc-python-probe',scopes=None):
        payload=parse(qr)
        if (payload.host,payload.port)!=(self.host,self.port):raise ValueError('pairing_endpoint_mismatch')
        self.sent_auth=True
        await self.send(json.dumps(dict(type='pairing.request',offer_id=payload.offer_id,challenge=payload.secret,
            device_id=device_id,device_name='PC Python 시험 클라이언트',scopes=scopes or payload.scopes.split(','))).encode())
        return await self.until(lambda m:m.get('type') in ('pairing.approved','pairing.denied'))

async def lan_port_closed(host,port):
    private_ipv4(host)
    def check():
        probe=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
        try:
            probe.settimeout(4);probe.bind((host,0))
            try:probe.connect((host,port))
            except ConnectionRefusedError:return True
            return False
        finally:probe.close()
    return await asyncio.to_thread(check)
