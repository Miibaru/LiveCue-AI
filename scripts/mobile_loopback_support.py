"""A-3a test provisioning/client. Secrets stay in memory or .work/mobile-link.

The real stream only pumps existing PinnedMemoryTLSClient and websockets SansIO.
No OS trust modification, TLS bypass, external hostname or capture/model path.
"""
import asyncio,hashlib,json,logging,os,ssl,subprocess,tempfile
from collections import deque
from pathlib import Path
from websockets.client import ClientProtocol
from websockets.frames import Frame,OP_TEXT,OP_BINARY,OP_CLOSE
from websockets.uri import parse_uri
from backend.livecue.security.tls_memory import PinnedMemoryTLSClient
from backend.livecue.api.mobile_link_server import decode_loopback_certificate

ROOT=Path(__file__).resolve().parents[1]
OPENSSL=Path('C:/Program Files/Git/usr/bin/openssl.exe')

def cleanup_probe_directory(folder):
    """Delete only a checked direct probe child and its allowlisted plain files."""
    folder=Path(folder).absolute();intended=ROOT.resolve()/'.work/mobile-link'
    allowed={'openssl.cnf','server.pem','server.key','entropy.rnd'}
    def linked(path):return path.is_symlink() or path.is_junction()
    if (intended.resolve()!=intended or linked(intended) or linked(folder)
            or folder.parent!=intended or folder.resolve().parent!=intended
            or not folder.name.startswith('probe-') or not folder.is_dir()):
        raise ValueError('probe_cleanup_path_rejected')
    files=list(folder.iterdir())
    if any(p.name not in allowed or linked(p) or not p.is_file() for p in files):
        raise ValueError('probe_cleanup_contents_rejected')
    # No recursive deletion: unexpected directories/files are never traversed.
    for path in files:path.unlink()
    folder.rmdir()


def provision_certificate():
    directory=ROOT/'.work/mobile-link';directory.mkdir(parents=True,exist_ok=True)
    if directory.is_symlink() or directory.resolve()!=ROOT.resolve()/'.work/mobile-link':raise ValueError('certificate_directory_invalid')
    owned=Path(tempfile.mkdtemp(prefix='probe-',dir=directory))
    try:return _provision_owned(owned)
    except BaseException:
        cleanup_probe_directory(owned)
        raise


def _provision_owned(owned):
    config=owned/'openssl.cnf'
    config.write_text('[req]\nprompt=no\ndistinguished_name=dn\n[dn]\nCN=LiveCue Loopback Probe\n',encoding='ascii')
    cert,key=owned/'server.pem',owned/'server.key'
    env={'SystemRoot':os.environ.get('SystemRoot','C:\\Windows'),'PATH':str(OPENSSL.parent),
         'OPENSSL_CONF':str(config),'OPENSSL_CONF_INCLUDE':str(owned),'RANDFILE':str(owned/'entropy.rnd')}
    args=[str(OPENSSL),'req','-new','-x509','-newkey','ec','-pkeyopt','ec_paramgen_curve:P-256',
        '-noenc','-sha256','-batch','-config',str(config),'-days','30','-keyout',str(key),'-out',str(cert),
        '-subj','/CN=LiveCue Loopback Probe','-addext','subjectAltName=IP:127.0.0.1',
        '-addext','basicConstraints=critical,CA:FALSE','-addext','keyUsage=critical,digitalSignature',
        '-addext','extendedKeyUsage=serverAuth','-addext','subjectKeyIdentifier=hash',
        '-addext','authorityKeyIdentifier=keyid:always']
    result=subprocess.run(args,cwd=owned,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=15)
    if result.returncode:raise RuntimeError('certificate_generation_failed')
    # Decode public metadata only, never print/serialize the key.
    info=decode_loopback_certificate(cert)
    if info.get('subjectAltName')!=(('IP Address','127.0.0.1'),):raise RuntimeError('certificate_san_invalid')
    return cert,key

def fingerprint(cert):return hashlib.sha256(ssl.PEM_cert_to_DER_cert(Path(cert).read_text(encoding='ascii'))).hexdigest()

class LoopbackClient:
    def __init__(self,port,cert,credential,*,pin=None,host_header=None):
        if type(port) is not int or not 1<=port<=65535:raise ValueError('loopback_port_required')
        self.port=port;self.credential=credential;self.host_header=host_header;self.sent_auth=False
        self.tls=PinnedMemoryTLSClient(ca_pem=Path(cert).read_text(encoding='ascii'),hostname='127.0.0.1',
            pinned_sha256=pin or fingerprint(cert))
        quiet=logging.Logger('livecue.silent.probe');quiet.disabled=True
        self.ws=ClientProtocol(parse_uri('wss://127.0.0.1:'+str(port)+'/v1/control'),
            subprotocols=['livecue.control.v1'],max_size=65536,logger=quiet)
        self.reader=self.writer=None;self.messages=deque(maxlen=32);self.closed=False
    async def flush(self):
        while data:=self.tls.drain_ciphertext():self.writer.write(data)
        await asyncio.wait_for(self.writer.drain(),1)
    async def incoming(self):
        data=await asyncio.wait_for(self.reader.read(65536),4)
        if not data:raise ConnectionError('peer_closed')
        self.tls.feed_ciphertext(data)
    async def connect(self):
        self.reader,self.writer=await asyncio.open_connection('127.0.0.1',self.port,family=__import__('socket').AF_INET)
        try:
            while True:
                ready=self.tls.handshake_step();await self.flush()
                if ready:break
                await self.incoming()
            request=self.ws.connect()
            if self.host_header is not None:del request.headers['Host'];request.headers['Host']=self.host_header
            request.headers['Authorization']='Bearer '+self.credential.token
            request.headers['X-LiveCue-Token-Id']=self.credential.token_id
            request.headers['X-LiveCue-Device-Id']=self.credential.device_id
            self.ws.send_request(request);self.sent_auth=True
            await self.send_plain(b''.join(self.ws.data_to_send()))
            self.hello=await self.until(lambda m:m.get('type')=='connection.ready')
            return self
        except BaseException:await self.close();raise
    async def send_plain(self,wire):
        self.tls.write_plaintext(wire);await self.flush()
    async def send(self,wire):
        self.ws.send_binary(wire);await self.send_plain(b''.join(self.ws.data_to_send()))
    async def until(self,predicate):
        for _ in range(128):
            while self.messages:
                message=self.messages.popleft()
                if predicate(message):return message
            while (data:=self.tls.read_plaintext()) is not None:
                if not data:raise ConnectionError('tls_closed')
                self.ws.receive_data(data)
                for event in self.ws.events_received():
                    if isinstance(event,Frame) and event.opcode in (OP_TEXT,OP_BINARY):self.messages.append(json.loads(event.data))
                    elif isinstance(event,Frame) and event.opcode==OP_CLOSE:self.closed=True
                if self.closed and not self.messages:raise ConnectionError('websocket_closed')
            if not self.messages:await self.incoming()
        raise TimeoutError('probe_message_limit')
    async def close(self):
        if self.writer is not None:
            self.writer.close()
            try:await asyncio.wait_for(self.writer.wait_closed(),1)
            except Exception:pass
        self.tls.close()

async def port_closed(port):
    def refused():
        import socket
        try:connection=socket.create_connection(('127.0.0.1',port),timeout=4)
        except ConnectionRefusedError:return True
        connection.close();return False
    return await asyncio.to_thread(refused)
