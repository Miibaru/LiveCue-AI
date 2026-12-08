"""One bounded pairing exchange, tied to its TLS channel and local UI decision."""
import asyncio,json,threading,time,unicodedata
from dataclasses import dataclass,field
from .pairing import DeviceScope,PairingDenied
from .pairing_payload import PairingPayload,encode,confirmation_number

@dataclass(frozen=True)
class PendingDeviceView:
    request_id:str=field(repr=False)
    device_id:str=field(repr=False)
    name:str=field(repr=False)
    requested_at:float
    number:str=field(repr=False)

class PairingInbox:
    def __init__(self,registry,*,clock=time.monotonic):
        self.registry=registry;self._lock=threading.RLock();self._offer=None;self._exchange=None
        self._qr=None;self._number=None;self._devices=()
        self._clock=clock
    def open(self,host,port,fingerprint,*,ttl=60):
        if type(ttl) is not int or not 60<=ttl<=120:raise PairingDenied()
        with self._lock:
            self.cancel()
            self._exchange=None
            offer=self.registry.open_window(fingerprint,frozenset(DeviceScope),ttl=ttl,user_confirmed=True)
            self._offer=offer;self._number=confirmation_number(fingerprint,offer.challenge,offer.offer_id)
            self._qr=encode(PairingPayload(host,port,fingerprint,offer.offer_id,offer.challenge,int(time.time())+ttl,
                ','.join(sorted(s.value for s in offer.scopes))))
            return self._qr,self._number
    def remaining(self):
        with self._lock:
            remaining=max(0,int(self._offer.expires_at-self._clock())) if self._offer else 0
            if not remaining and self._exchange is None:self.cancel()
            return remaining
    def has_window(self):
        with self._lock:return self.remaining()>0 and self._exchange is None
    def cancel(self):
        with self._lock:
            self.registry.cancel_pairing(user_confirmed=True)
            if self._exchange is not None:self._exchange.deny()
            self._offer=self._qr=self._number=None
    def pending(self):
        with self._lock:
            self.remaining()
            if self._exchange is not None and not self._exchange.decided and self._clock()>=self._exchange.pending.expires_at:self._exchange.deny()
            return self._exchange.view if self._exchange is not None and not self._exchange.decided else None
    def has_exchange(self):
        """A requested or decided exchange outlives its QR window."""
        with self._lock:return self._exchange is not None
    def decide(self,request_id,approved):
        if type(approved) is not bool:raise PairingDenied()
        with self._lock:
            self.remaining();exchange=self._exchange
            if exchange is None or exchange.view.request_id!=request_id or exchange.decided:raise PairingDenied()
            if not approved:exchange.deny();return
            credential=self.registry.approve(exchange.pending,user_confirmed=True)
            exchange.credential=credential;exchange.decided=True
            self._devices=((exchange.view,credential.expires_at),)
            exchange.wake()
    def devices(self):
        with self._lock:
            self._devices=tuple(row for row in self._devices if row[1]>self._clock())
            return tuple(row[0] for row in self._devices)
    def revoke(self,device_id):
        with self._lock:
            self.registry.revoke_device(device_id,user_confirmed=True)
            self._devices=tuple(row for row in self._devices if row[0].device_id!=device_id)
            if self._exchange is not None and self._exchange.view is not None and self._exchange.view.device_id==device_id:self._exchange.deny()

class PairingExchange:
    def __init__(self,inbox,fingerprint):
        self.inbox=inbox;self.fingerprint=fingerprint;self.requested=asyncio.Event();self.changed=asyncio.Event()
        self.loop=None;self.pending=None;self.view=None;self.credential=None;self.decided=False;self.delivered=False
        self.seen=False;self.closed=False
    @staticmethod
    def _object(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise PairingDenied()
            result[key]=value
        return result
    def submit(self,wire):
        if self.seen or self.closed or type(wire) is not bytes or len(wire)>2048:raise PairingDenied()
        self.seen=True;self.loop=asyncio.get_running_loop()
        row=json.loads(wire.decode('utf-8'),object_pairs_hook=self._object)
        if (type(row) is not dict or set(row)!={'type','offer_id','challenge','device_id','device_name','scopes'}
                or row['type']!='pairing.request' or type(row['device_name']) is not str or not 1<=len(row['device_name'])<=40
                or any(unicodedata.category(c).startswith('C') or not c.isprintable() for c in row['device_name']) or type(row['scopes']) is not list
                or not 1<=len(row['scopes'])<=3 or any(type(s) is not str for s in row['scopes'])
                or len(set(row['scopes']))!=len(row['scopes'])):raise PairingDenied()
        scopes=frozenset(DeviceScope(s) for s in row['scopes'])
        with self.inbox._lock:
            offer=self.inbox._offer
            if offer is None or self.inbox._exchange is not None:raise PairingDenied()
            pending=self.inbox.registry.request_pairing(row['offer_id'],row['challenge'],row['device_id'],scopes,self.fingerprint,pending_ttl=120)
            self.pending=pending;self.view=PendingDeviceView(pending.request_id,pending.device_id,row['device_name'],time.time(),self.inbox._number)
            self.inbox._exchange=self;self.requested.set()
    def wake(self):
        if self.loop is not None and not self.loop.is_closed():self.loop.call_soon_threadsafe(self.changed.set)
    def deny(self):
        with self.inbox._lock:
            if self.credential is not None and not self.delivered:
                self.inbox.registry.revoke_device(self.credential.device_id,user_confirmed=True)
                self.inbox._devices=()
            self.credential=None;self.decided=True;self.wake()
    async def result(self,request_timeout=3):
        try:
            await asyncio.wait_for(self.requested.wait(),request_timeout)
            remaining=min(120,max(0,self.pending.expires_at-self.inbox._clock()))
            await asyncio.wait_for(self.changed.wait(),remaining)
            with self.inbox._lock:
                if self.closed or self.credential is None:return {'type':'pairing.denied'}
                c=self.credential
                if self.inbox._clock()>=c.expires_at:return {'type':'pairing.denied'}
                return dict(type='pairing.approved',token_id=c.token_id,token=c.token,device_id=c.device_id,
                    expires_in=max(0,int(c.expires_at-self.inbox._clock())))
        except (TimeoutError,PairingDenied):
            self.deny();return {'type':'pairing.denied'}
    def close(self):
        with self.inbox._lock:
            self.closed=True
            if not self.delivered:self.deny()
            self.credential=None
            if self.inbox._exchange is self:
                self.inbox._exchange=None;self.inbox._offer=self.inbox._qr=self.inbox._number=None
                self.inbox.registry.cancel_pairing(user_confirmed=True)
