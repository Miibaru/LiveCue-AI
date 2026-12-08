"""Default-denied CPU probe authority contract, not a human consent UI/launcher.

Only trusted composition supplies a resolver. Records/JSON/bools alone are not
an issuer. A fixed shared SQLite consumption ledger burns one reviewed approval
before any starter callback, including cancellation/failure/unconfirmed return.
No SDK, process, model, microphone or network operation exists in this module.
"""
from dataclasses import dataclass
import asyncio,hashlib,json,math,os,sqlite3,threading,time
from pathlib import Path
from types import MappingProxyType

from ..domain.engines import identifier
from ..providers.contracts import Cancellation
from ..workers.whisper_cpu_fence import CPUProbeScope

CPU_LIMITS=MappingProxyType({'device':'CPU','root_launches':1,'model_loads':1,'inference_calls':1,
    'process_commit_bytes':2147483648,'job_commit_bytes':2147483648,'configured_active_limit':1,
    'startup_seconds':45,'verify_seconds':20,'load_seconds':20,'generate_seconds':5,
    'cleanup_seconds':3,'total_seconds':60})

def _digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()
CPU_RESOURCE_SHA256=_digest(dict(CPU_LIMITS))

def _sha(value):
    return type(value) is str and len(value)==64 and all(c in '0123456789abcdef' for c in value)

class CPUAuthorizationDenied(ValueError):
    def __init__(self,code='not_authorized'):
        allowed={'not_authorized','invalid_scope','invalid_state','wrong_owner','clock',
            'cancelled','stale','expired','already_spent','storage_unavailable','starter_failed'}
        self.code=code if code in allowed else 'not_authorized'
        super().__init__('cpu_probe_'+self.code)

@dataclass(frozen=True,repr=False)
class CPUExecutionSpec:
    source_sha256:str
    inputs_sha256:str
    resource_sha256:str
    model_binding_sha256:str
    def __post_init__(self):
        if (not all(_sha(v) for v in (self.source_sha256,self.inputs_sha256,self.resource_sha256,self.model_binding_sha256))
                or self.resource_sha256!=CPU_RESOURCE_SHA256):raise CPUAuthorizationDenied('invalid_scope')
    @property
    def binding_sha256(self):
        self.__post_init__()
        return _digest([self.source_sha256,self.inputs_sha256,self.resource_sha256,self.model_binding_sha256,dict(CPU_LIMITS)])
    def matches(self,scope):
        if type(scope) is not CPUProbeScope:return False
        try:
            self.__post_init__();scope.__post_init__()
            return (scope.source_sha256==self.source_sha256 and scope.inputs_sha256==self.inputs_sha256
                and scope.resource_sha256==self.resource_sha256 and scope.plan.binding_sha256==self.model_binding_sha256)
        except Exception:return False

@dataclass(frozen=True,repr=False)
class ReviewedCPUApproval:
    """Trusted resolver metadata; constructing this is not proof of a human act."""
    approval_id:str
    spec:CPUExecutionSpec
    starts_at:int
    expires_at:int
    user_confirmed:bool
    def __post_init__(self):
        if (not identifier(self.approval_id,64) or type(self.spec) is not CPUExecutionSpec
                or type(self.starts_at) is not int or type(self.expires_at) is not int
                or not 0<self.starts_at<self.expires_at<=10**12
                or self.expires_at-self.starts_at>3600 or type(self.user_confirmed) is not bool):
            raise CPUAuthorizationDenied()
        self.spec.__post_init__()
    @property
    def binding_sha256(self):
        self.__post_init__()
        return _digest([self.approval_id,self.spec.binding_sha256,self.starts_at,self.expires_at,self.user_confirmed])

class CPUProbeUseLedger:
    """Durable metadata only. Trusted composition must pin one shared path.

    No database is opened until consume. This does not protect against a hostile
    local user rolling back/deleting the database or replacing the Python code.
    """
    MAX_CONSUMPTIONS=256
    def __init__(self,path):
        path=Path(path)
        if (not path.is_absolute() or path.is_symlink() or path.resolve()!=path
                or not path.parent.is_dir()):raise CPUAuthorizationDenied('storage_unavailable')
        self.path=path
    def _connect(self):
        connection=sqlite3.connect(str(self.path),timeout=.2,isolation_level=None)
        try:
            connection.execute('PRAGMA synchronous=FULL')
            connection.execute('PRAGMA trusted_schema=OFF')
            connection.execute('PRAGMA journal_mode=DELETE')
            return connection
        except Exception:connection.close();raise
    def consume(self,record,scope_binding,now):
        if (type(record) is not ReviewedCPUApproval or not _sha(scope_binding)
                or type(now) not in (int,float) or not math.isfinite(now)):
            raise CPUAuthorizationDenied()
        record.__post_init__()
        if record.user_confirmed is not True or not record.starts_at<=now<record.expires_at:raise CPUAuthorizationDenied()
        connection=None
        try:
            connection=self._connect();connection.execute('BEGIN IMMEDIATE')
            connection.execute('CREATE TABLE IF NOT EXISTS cpu_probe_consumption '
                '(approval_id TEXT PRIMARY KEY,record_sha256 TEXT NOT NULL,spec_sha256 TEXT NOT NULL,'
                'scope_sha256 TEXT NOT NULL,consumed_at REAL NOT NULL,expires_at INTEGER NOT NULL)')
            if connection.execute('SELECT 1 FROM cpu_probe_consumption WHERE approval_id=?',(record.approval_id,)).fetchone():
                raise CPUAuthorizationDenied('already_spent')
            if connection.execute('SELECT COUNT(*) FROM cpu_probe_consumption').fetchone()[0]>=self.MAX_CONSUMPTIONS:
                raise CPUAuthorizationDenied('storage_unavailable')
            connection.execute('INSERT INTO cpu_probe_consumption VALUES (?,?,?,?,?,?)',
                (record.approval_id,record.binding_sha256,record.spec.binding_sha256,scope_binding,now,record.expires_at))
            connection.commit()
        except CPUAuthorizationDenied:raise
        except Exception:raise CPUAuthorizationDenied('storage_unavailable') from None
        finally:
            if connection is not None:
                try:
                    if connection.in_transaction:connection.rollback()
                finally:connection.close()

@dataclass(frozen=True,repr=False)
class _CPUExecutionPermit:
    nonce:object

class CPUProbeExecutionBroker:
    """One owner/one attempt per broker; the shared ledger enforces global use.

    Resolver/current callbacks are trusted bounded local metadata composition.
    They are not authenticated here and must never come from decoded content.
    The real resolver and fixed native starter are deliberately not installed.
    """
    def __init__(self,ledger=None,*,resolve_approval=None,is_current=None,clock=time.time,monotonic_clock=time.monotonic):
        if (ledger is not None and type(ledger) is not CPUProbeUseLedger
                or resolve_approval is not None and not callable(resolve_approval)
                or is_current is not None and not callable(is_current) or not callable(clock) or not callable(monotonic_clock)):
            raise CPUAuthorizationDenied()
        self._ledger=ledger;self._resolve=resolve_approval;self._current=is_current;self._clock=clock;self._mono=monotonic_clock
        self._owner=None;self._pid=None;self._last=None;self._in_callback=False
        self._lock=threading.RLock();self._state='new';self._permit=None;self._scope=None;self._cancel=None
        self._record=None;self._binding=None;self._record_binding=None;self._durable=False
        self._token_deadline=None
    @property
    def status(self):return dict(state=self._state,durable_consumption=self._durable)
    def _owned(self,bind=False):
        if self._in_callback or threading.current_thread() is threading.main_thread():raise CPUAuthorizationDenied('wrong_owner')
        try:asyncio.get_running_loop()
        except RuntimeError:pass
        else:raise CPUAuthorizationDenied('wrong_owner')
        current=threading.current_thread();pid=os.getpid()
        if bind and self._owner is None:self._owner=current;self._pid=pid
        if current is not self._owner or pid!=self._pid:raise CPUAuthorizationDenied('wrong_owner')
    def _call(self,fn,*args):
        if self._in_callback:raise CPUAuthorizationDenied('invalid_state')
        self._in_callback=True
        try:return fn(*args)
        finally:self._in_callback=False
    def _now(self):
        try:now=self._call(self._clock)
        except Exception:raise CPUAuthorizationDenied('clock') from None
        if (type(now) not in (int,float) or not math.isfinite(now) or now<0
                or self._last is not None and now<self._last):raise CPUAuthorizationDenied('clock')
        self._last=now;return now
    def _allowed(self):
        try:
            self._scope.__post_init__()
            if self._scope.binding_sha256!=self._binding:raise CPUAuthorizationDenied('invalid_scope')
            now=self._now();record=self._call(self._resolve,self._record.approval_id)
            if type(record) is not ReviewedCPUApproval:raise CPUAuthorizationDenied()
            record.__post_init__()
            if record.binding_sha256!=self._record_binding or record.user_confirmed is not True:raise CPUAuthorizationDenied()
            if not record.starts_at<=now<record.expires_at:raise CPUAuthorizationDenied('expired')
            if self._cancel.cancelled:raise CPUAuthorizationDenied('cancelled')
            if self._call(self._current,self._scope) is not True:raise CPUAuthorizationDenied('stale')
            now=self._now()
            if not record.starts_at<=now<record.expires_at:raise CPUAuthorizationDenied('expired')
            if self._cancel.cancelled:raise CPUAuthorizationDenied('cancelled')
            if self._scope.binding_sha256!=self._binding:raise CPUAuthorizationDenied('invalid_scope')
            if self._cancel._clock is not self._mono or self._cancel._deadline!=self._token_deadline:
                raise CPUAuthorizationDenied('invalid_scope')
            return now
        except CPUAuthorizationDenied:raise
        except Exception:raise CPUAuthorizationDenied() from None
    def reserve(self,approval_id,scope,cancellation):
        with self._lock:
            self._owned(bind=True)
            if self._state!='new':raise CPUAuthorizationDenied('invalid_state')
            self._state='reserving'
            try:
                if (self._ledger is None or self._resolve is None or self._current is None
                        or not identifier(approval_id,64) or type(scope) is not CPUProbeScope
                        or type(cancellation) is not Cancellation):raise CPUAuthorizationDenied()
                scope.__post_init__();record=self._call(self._resolve,approval_id)
                if type(record) is not ReviewedCPUApproval:raise CPUAuthorizationDenied()
                record.__post_init__()
                if record.approval_id!=approval_id or not record.spec.matches(scope):raise CPUAuthorizationDenied('invalid_scope')
                mono=self._call(self._mono);deadline=cancellation._deadline
                if (type(mono) not in (int,float) or not math.isfinite(mono) or mono<0
                        or type(deadline) not in (int,float) or not math.isfinite(deadline)
                        or cancellation._clock is not self._mono or not mono<deadline<=mono+60):
                    raise CPUAuthorizationDenied('invalid_scope')
                self._scope=scope;self._cancel=cancellation;self._record=record;self._token_deadline=deadline
                self._binding=scope.binding_sha256;self._record_binding=record.binding_sha256
                now=self._allowed()
                if record.expires_at-now<60:raise CPUAuthorizationDenied('expired')
                # An exception after COMMIT may hide a consumed approval. Never
                # report an unconfirmed transaction as unspent/refundable.
                self._durable=None
                self._ledger.consume(record,self._binding,now);self._durable=True
                self._allowed()
                self._permit=_CPUExecutionPermit(object());self._state='reserved';return self._permit
            except Exception as error:
                self._state='denied'
                if self._cancel is not None:self._cancel.cancel()
                if isinstance(error,CPUAuthorizationDenied):raise
                raise CPUAuthorizationDenied() from None
    def _permit_matches(self,permit,scope,cancellation):
        try:
            return (permit is self._permit and type(permit) is _CPUExecutionPermit
                    and type(scope) is CPUProbeScope and scope.binding_sha256==self._binding
                    and cancellation is self._cancel)
        except Exception:return False
    def begin(self,permit,scope,cancellation,starter):
        self._owned()
        with self._lock:
            if self._state!='reserved' or not self._permit_matches(permit,scope,cancellation) or not callable(starter):
                raise CPUAuthorizationDenied('invalid_state')
            self._state='begun' # Irreversible before any trusted native starter.
            try:self._allowed()
            except Exception:self._state='denied';self._cancel.cancel();raise
            try:return starter()
            except Exception:
                self._state='failed';self._cancel.cancel();raise CPUAuthorizationDenied('starter_failed') from None
    def allows_phase(self,permit,scope,cancellation):
        self._owned()
        with self._lock:
            if self._state!='begun' or not self._permit_matches(permit,scope,cancellation):return False
            try:self._allowed();return True
            except Exception:self._state='denied';self._cancel.cancel();return False
    def finish(self,permit):
        self._owned()
        with self._lock:
            if permit is not self._permit or self._state not in ('begun','denied','failed'):return False
            self._state='finished';return True
