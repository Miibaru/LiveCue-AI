"""Prepared bounded CPU session authority; no real issuer/native runner installed.

Trusted composition must pin a shared ledger and authenticated resolver. Tests
use counterfeit grants and fixed synthetic PCM only. Records/JSON/bools do not
authenticate a human. This code executes no model/network/process operation.
"""
from contextlib import contextmanager
from dataclasses import dataclass,replace
from types import MappingProxyType
import asyncio,hashlib,json,math,os,sqlite3,threading,time
from pathlib import Path
from ..domain.engines import identifier
from ..providers.contracts import Cancellation
from ..providers.product_stt_contract import PreparedLocalSTTRequest
from ..workers.stt_protocol import decode_request
from ..workers.whisper_cpu_fence import PROBE_PCM

PURPOSE='bounded-local-stt-session-v1'
def _digest(value):return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()
LIMITS=MappingProxyType(dict(device='CPU',root_launches=1,model_loads=1,requests=2,pcm_each=32000,pcm_total=64000,
    input_kind='fixed_synthetic_pcm',pcm_sha256=hashlib.sha256(PROBE_PCM).hexdigest(),
    process_commit=2147483648,job_commit=2147483648,startup_seconds=45,session_seconds=60,request_seconds=5,cleanup_seconds=3))
RESOURCE_SHA256=_digest(dict(LIMITS))
def _sha(v):return type(v) is str and len(v)==64 and all(c in '0123456789abcdef' for c in v)
def _number(v):return type(v) in (int,float) and math.isfinite(v) and v>=0
class ProductSTTDenied(ValueError):
    def __init__(self,code='not_authorized'):
        self.code=code if code in {'not_authorized','invalid','owner','state','expired','stale','spent','storage','budget','starter_failed'} else 'invalid'
        super().__init__('product_stt_'+self.code)

@dataclass(frozen=True,repr=False)
class ProductSTTSpec:
    source_sha256:str
    inputs_sha256:str
    model_binding_sha256:str
    registration_id:str
    resource_sha256:str=RESOURCE_SHA256
    def __post_init__(self):
        if (not all(_sha(v) for v in (self.source_sha256,self.inputs_sha256,self.model_binding_sha256,self.resource_sha256))
                or not identifier(self.registration_id,64) or self.resource_sha256!=RESOURCE_SHA256):raise ProductSTTDenied('invalid')
    @property
    def binding_sha256(self):
        self.__post_init__();return _digest([PURPOSE,self.source_sha256,self.inputs_sha256,self.model_binding_sha256,
            self.registration_id,self.resource_sha256,dict(LIMITS)])

@dataclass(frozen=True,repr=False)
class ReviewedProductSTTGrant:
    grant_id:str
    spec:ProductSTTSpec
    starts_at:int
    expires_at:int
    user_confirmed:bool
    purpose:str=PURPOSE
    def __post_init__(self):
        if (not identifier(self.grant_id,64) or not self.grant_id.startswith('product-stt-') or type(self.spec) is not ProductSTTSpec
                or self.purpose!=PURPOSE or type(self.purpose) is not str or type(self.user_confirmed) is not bool
                or type(self.starts_at) is not int or type(self.expires_at) is not int
                or not 0<self.starts_at<self.expires_at<=10**12 or self.expires_at-self.starts_at>3600):raise ProductSTTDenied()
        self.spec.__post_init__()
    @property
    def binding_sha256(self):
        self.__post_init__();return _digest([self.grant_id,self.spec.binding_sha256,self.starts_at,self.expires_at,self.user_confirmed,self.purpose])

class ProductSTTUseLedger:
    MAX_GRANTS=256
    def __init__(self,path):
        p=Path(path)
        if not p.is_absolute() or p.resolve()!=p or p.is_symlink() or not p.parent.is_dir():raise ProductSTTDenied('storage')
        self.path=p
    @contextmanager
    def _transaction(self):
        db=None
        try:
            db=sqlite3.connect(str(self.path),timeout=.2,isolation_level=None)
            db.execute('PRAGMA synchronous=FULL');db.execute('PRAGMA trusted_schema=OFF');db.execute('PRAGMA journal_mode=DELETE')
            db.execute('BEGIN IMMEDIATE');yield db;db.commit()
        except ProductSTTDenied:raise
        except Exception:raise ProductSTTDenied('storage') from None
        finally:
            if db is not None:
                try:
                    if db.in_transaction:db.rollback()
                finally:db.close()
    @staticmethod
    def _record(record):
        if type(record) is not ReviewedProductSTTGrant:raise ProductSTTDenied()
        record.__post_init__()
        if record.user_confirmed is not True:raise ProductSTTDenied()
    def consume(self,record,now):
        self._record(record)
        if not _number(now) or not record.starts_at<=now<record.expires_at:raise ProductSTTDenied()
        with self._transaction() as db:
            db.execute('CREATE TABLE IF NOT EXISTS product_stt_grants (grant_id TEXT PRIMARY KEY,record_sha TEXT NOT NULL,'
                'spec_sha TEXT NOT NULL,consumed_at REAL NOT NULL,expires_at INTEGER NOT NULL,requests INTEGER NOT NULL,pcm_bytes INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS product_stt_requests (grant_id TEXT NOT NULL,request_sha TEXT NOT NULL,pcm_bytes INTEGER NOT NULL,'
                'PRIMARY KEY(grant_id,request_sha))')
            if db.execute('SELECT 1 FROM product_stt_grants WHERE grant_id=?',(record.grant_id,)).fetchone():raise ProductSTTDenied('spent')
            if db.execute('SELECT COUNT(*) FROM product_stt_grants').fetchone()[0]>=self.MAX_GRANTS:raise ProductSTTDenied('budget')
            db.execute('INSERT INTO product_stt_grants VALUES(?,?,?,?,?,0,0)',
                (record.grant_id,record.binding_sha256,record.spec.binding_sha256,now,record.expires_at))
    def charge(self,record,request_sha,pcm_bytes):
        self._record(record)
        if not _sha(request_sha) or type(pcm_bytes) is not int or not 0<pcm_bytes<=LIMITS['pcm_each'] or pcm_bytes%2:raise ProductSTTDenied('invalid')
        with self._transaction() as db:
            row=db.execute('SELECT record_sha,spec_sha,requests,pcm_bytes FROM product_stt_grants WHERE grant_id=?',(record.grant_id,)).fetchone()
            if row is None or row[:2]!=(record.binding_sha256,record.spec.binding_sha256):raise ProductSTTDenied('storage')
            if db.execute('SELECT 1 FROM product_stt_requests WHERE grant_id=? AND request_sha=?',(record.grant_id,request_sha)).fetchone():raise ProductSTTDenied('spent')
            if row[2]>=LIMITS['requests'] or row[3]+pcm_bytes>LIMITS['pcm_total']:raise ProductSTTDenied('budget')
            db.execute('INSERT INTO product_stt_requests VALUES(?,?,?)',(record.grant_id,request_sha,pcm_bytes))
            db.execute('UPDATE product_stt_grants SET requests=requests+1,pcm_bytes=pcm_bytes+? WHERE grant_id=?',(pcm_bytes,record.grant_id))

@dataclass(frozen=True,repr=False)
class _ProductPermit:
    nonce:object

class ProductSTTExecutionBroker:
    """Single owner/lifetime and no pending queue; native containment is separate."""
    def __init__(self,ledger=None,*,resolve_grant=None,is_runtime_current=None,is_request_current=None,clock=time.time,monotonic_clock=time.monotonic):
        if (ledger is not None and type(ledger) is not ProductSTTUseLedger or any(v is not None and not callable(v)
                for v in (resolve_grant,is_runtime_current,is_request_current)) or not callable(clock) or not callable(monotonic_clock)):
            raise ProductSTTDenied()
        self._ledger=ledger;self._resolve=resolve_grant;self._runtime_current=is_runtime_current;self._request_current=is_request_current
        self._clock=clock;self._mono=monotonic_clock;self._owner=None;self._pid=None;self._callback=False
        self._state='new';self._permit=None;self._record=None;self._record_sha=None;self._spec=None;self._runtime=None;self._token=None
        self._last_wall=self._last_mono=None;self._active=None;self._durable=False;self._charged=0;self._count=0
    @property
    def status(self):return dict(state=self._state,durable_consumption=self._durable,confirmed_requests=self._charged,active=self._active is not None)
    def _owned(self,bind=False):
        if self._callback or threading.current_thread() is threading.main_thread():raise ProductSTTDenied('owner')
        try:asyncio.get_running_loop()
        except RuntimeError:pass
        else:raise ProductSTTDenied('owner')
        if bind and self._owner is None:self._owner=threading.current_thread();self._pid=os.getpid()
        if self._owner is not threading.current_thread() or self._pid!=os.getpid():raise ProductSTTDenied('owner')
    def _call(self,fn,*args):
        self._callback=True
        try:return fn(*args)
        finally:self._callback=False
    def _invalidate(self):
        self._state='denied'
        if self._token is not None:self._token.cancel()
        if self._active is not None:self._active[0]._token.cancel()
    def _check(self):
        try:
            wall=self._call(self._clock);mono=self._call(self._mono)
            if (not _number(wall) or not _number(mono) or self._last_wall is not None and wall<self._last_wall
                    or self._last_mono is not None and mono<self._last_mono):raise ProductSTTDenied('expired')
            self._last_wall=wall;self._last_mono=mono
            record=self._call(self._resolve,self._record.grant_id)
            if type(record) is not ReviewedProductSTTGrant or record.binding_sha256!=self._record_sha:raise ProductSTTDenied()
            if not record.starts_at<=wall<record.expires_at:raise ProductSTTDenied('expired')
            if (self._token._clock is not self._mono or self._token._event is not self._event
                    or self._token._deadline!=self._deadline or self._event.is_set() or mono>=self._deadline):raise ProductSTTDenied('expired')
            if self._spec.binding_sha256!=record.spec.binding_sha256 or self._call(self._runtime_current,self._runtime) is not True:
                raise ProductSTTDenied('stale')
            # Recheck after trusted metadata callbacks, using the same clocks/token.
            wall2=self._call(self._clock);mono2=self._call(self._mono)
            if (not _number(wall2) or not _number(mono2) or wall2<wall or mono2<mono
                    or wall2>=record.expires_at or mono2>=self._deadline or self._event.is_set()):raise ProductSTTDenied('expired')
            if (record.binding_sha256!=self._record_sha or self._spec.binding_sha256!=record.spec.binding_sha256
                    or self._token._clock is not self._mono or self._token._event is not self._event
                    or self._token._deadline!=self._deadline):raise ProductSTTDenied('stale')
            self._last_wall=wall2;self._last_mono=mono2;return wall2
        except ProductSTTDenied:self._invalidate();raise
        except Exception:self._invalidate();raise ProductSTTDenied() from None
    def reserve(self,grant_id,spec,runtime_identity,cancellation):
        self._owned(bind=True)
        if self._state!='new':raise ProductSTTDenied('state')
        self._state='reserving'
        try:
            if (self._ledger is None or self._resolve is None or self._runtime_current is None or self._request_current is None
                    or type(spec) is not ProductSTTSpec or type(runtime_identity) is not object or type(cancellation) is not Cancellation):raise ProductSTTDenied()
            spec.__post_init__();record=self._call(self._resolve,grant_id)
            if type(record) is not ReviewedProductSTTGrant or record.grant_id!=grant_id or record.user_confirmed is not True:raise ProductSTTDenied()
            record.__post_init__()
            if record.spec.binding_sha256!=spec.binding_sha256:raise ProductSTTDenied('invalid')
            mono=self._call(self._mono);deadline=cancellation._deadline
            if not _number(mono) or not _number(deadline) or not mono<deadline<=mono+LIMITS['session_seconds'] or cancellation._clock is not self._mono:
                raise ProductSTTDenied('invalid')
            self._record=record;self._record_sha=record.binding_sha256;self._spec=replace(spec);self._runtime=runtime_identity
            self._token=cancellation;self._deadline=deadline;self._event=cancellation._event
            wall=self._check()
            if record.expires_at-wall<LIMITS['session_seconds']:raise ProductSTTDenied('expired')
            self._durable=None;self._ledger.consume(record,wall);self._durable=True
            self._check();self._permit=_ProductPermit(object());self._state='reserved';return self._permit
        except Exception as error:
            self._invalidate()
            if isinstance(error,ProductSTTDenied):raise
            raise ProductSTTDenied() from None
    def begin_session(self,permit,model_binding_sha256,starter):
        self._owned()
        if permit is not self._permit or self._state!='reserved' or model_binding_sha256!=self._spec.model_binding_sha256 or not callable(starter):raise ProductSTTDenied('state')
        self._state='starting';self._check()
        try:
            value=self._call(starter);self._check();self._state='ready';return value
        except Exception as error:
            self._invalidate()
            if isinstance(error,ProductSTTDenied):raise
            raise ProductSTTDenied('starter_failed') from None
    def _scope(self,scope):
        if type(scope) is not PreparedLocalSTTRequest or scope._clock is not self._mono:raise ProductSTTDenied('invalid')
        if scope.purpose!='product-stt-request-v1' or scope.input_kind!='synthetic_pcm':raise ProductSTTDenied('invalid')
        metadata=(self._spec.source_sha256,self._spec.inputs_sha256,self._spec.resource_sha256,self._spec.registration_id)
        request=decode_request(scope._raw)
        if scope._metadata!=metadata or not scope.matches(scope._identity,request.settings,request.segment,scope._token):
            raise ProductSTTDenied('invalid')
        if hashlib.sha256(request.segment.pcm16).hexdigest()!=LIMITS['pcm_sha256']:raise ProductSTTDenied('invalid')
        expected=_digest([scope.purpose,scope.input_kind,hashlib.sha256(scope._raw).hexdigest(),*metadata])
        if scope.binding_sha256!=expected or self._call(self._request_current,scope._identity) is not True:raise ProductSTTDenied('stale')
        if (scope.binding_sha256!=expected or scope._metadata!=metadata
                or not scope.matches(scope._identity,request.settings,request.segment,scope._token)):raise ProductSTTDenied('stale')
        return len(request.segment.pcm16)
    def begin_request(self,permit,scope,starter):
        self._owned()
        if permit is not self._permit or self._state!='ready' or self._active is not None or not callable(starter):raise ProductSTTDenied('state')
        self._check();size=self._scope(scope);self._active=(scope,scope.binding_sha256)
        self._charged=None
        try:
            self._ledger.charge(self._record,scope.binding_sha256,size)
            # Counts are bounded and monotonically known only after confirmed COMMIT.
            self._charged=self._count+1;self._count=self._charged
            self._check();self._scope(scope);return self._call(starter)
        except Exception as error:
            self._invalidate()
            if isinstance(error,ProductSTTDenied):raise
            raise ProductSTTDenied('starter_failed') from None
    def finish_request(self,permit,scope):
        self._owned()
        if permit is not self._permit or self._state!='ready' or self._active is None or self._active[0] is not scope:return False
        try:
            self._check();self._scope(scope)
            if scope.binding_sha256!=self._active[1]:raise ProductSTTDenied('invalid')
            self._active=None;return True
        except Exception:self._invalidate();return False
    def close(self,permit):
        self._owned()
        if permit is not self._permit or self._state=='closed':return False
        self._invalidate();self._active=None;self._state='closed';return True
