"""One-shot CPU probe supervisor contract; no launcher, SDK or approval issuer.

Callbacks are trusted local composition, never decoded JSON/wire authorities.
The future native supervisor must enforce these deadlines by terminating its
owned Job. This cooperative state machine cannot interrupt a blocked DLL/call.
Final accept must itself commit under the original session's lock/fence.
"""
from dataclasses import dataclass,field,replace
import asyncio,hashlib,json,math,os,threading,time
from .stt_protocol import STTProcessRequest,encode_request,decode_request,decode_response
from .whisper_sdk_loader import WhisperLoadPlan

# Exact one-second non-speech synthetic pattern. Not a quality/accuracy corpus.
PROBE_PCM=b'\x00\x00\x00\x10\x00\x00\x00\xf0'*4000
PHASE_SECONDS={'verify':20,'load':20,'generate':5,'await_cleanup':3}
TOTAL_SECONDS=60

class CPUFenceDenied(ValueError):
    def __init__(self,code):
        allowed={'invalid_scope','invalid_callback','wrong_owner','invalid_state','not_authorized','cancelled',
                 'stale','deadline','clock','protocol','cleanup_unverified','not_accepted'}
        self.code=code if code in allowed else 'invalid_state'
        super().__init__('whisper_cpu_fence_'+self.code)

def _sha(value):
    return type(value) is str and len(value)==64 and all(c in '0123456789abcdef' for c in value)

@dataclass(frozen=True,repr=False)
class CPUProbeScope:
    plan:WhisperLoadPlan=field(repr=False)
    request:STTProcessRequest=field(repr=False)
    source_sha256:str
    inputs_sha256:str
    resource_sha256:str
    def __post_init__(self):
        try:
            if type(self.plan) is not WhisperLoadPlan or type(self.request) is not STTProcessRequest:raise ValueError()
            self.plan.__post_init__();captured=decode_request(encode_request(self.request))
            if (captured.settings.device!='CPU' or captured.settings.model!=self.plan.model or captured.settings.revision!=self.plan.revision
                    or captured.segment.pcm16!=PROBE_PCM or captured.segment.start_sample!=0 or captured.sequence!=1
                    or captured.budget_ms>5000 or not all(_sha(v) for v in (self.source_sha256,self.inputs_sha256,self.resource_sha256))):raise ValueError()
        except Exception:raise CPUFenceDenied('invalid_scope') from None
    @property
    def binding_sha256(self):
        self.__post_init__()
        values=[self.plan.binding_sha256,hashlib.sha256(encode_request(self.request)).hexdigest(),self.source_sha256,
                self.inputs_sha256,self.resource_sha256,PHASE_SECONDS,TOTAL_SECONDS]
        return hashlib.sha256(json.dumps(values,sort_keys=True,separators=(',',':')).encode()).hexdigest()

class CPUProbeFence:
    def __init__(self,scope,*,cancelled,is_current,cleanup_verified,accept,authorize=None,
                 simulated=False,synthetic_confirmed=False,clock=time.monotonic):
        if type(scope) is not CPUProbeScope:raise CPUFenceDenied('invalid_scope')
        scope.__post_init__()
        if (any(not callable(f) for f in (cancelled,is_current,cleanup_verified,accept,clock))
                or authorize is not None and not callable(authorize) or type(simulated) is not bool
                or simulated and synthetic_confirmed is not True):raise CPUFenceDenied('invalid_callback')
        self._scope=replace(scope,plan=replace(scope.plan),request=decode_request(encode_request(scope.request)))
        self._binding=scope.binding_sha256;self._cancelled=cancelled;self._current=is_current
        self._cleanup=cleanup_verified;self._accept=accept;self._authorize=authorize;self._simulated=simulated
        self._clock=clock;self._last=None;self._owner=None;self._pid=None;self._phase='new'
        self._total=self._deadline=None;self._pending=None;self._stop=threading.Event();self._lock=threading.RLock();self._in_callback=False
        self._publish_status()
    def request_stop(self):self._stop.set()
    @property
    def status(self):
        # Native watchdogs must not wait on a user callback holding the owner lock.
        return dict(self._snapshot)
    def _publish_status(self):
        self._snapshot=dict(phase=self._phase,phase_deadline=self._deadline,total_deadline=self._total,
            pending=self._pending is not None,simulated=self._simulated,binding_sha256=self._binding)
    def _owned(self,*,bind=False):
        if self._in_callback:raise CPUFenceDenied('invalid_state')
        if threading.current_thread() is threading.main_thread():raise CPUFenceDenied('wrong_owner')
        try:asyncio.get_running_loop()
        except RuntimeError:pass
        else:raise CPUFenceDenied('wrong_owner')
        current=threading.current_thread();pid=os.getpid()
        with self._lock:
            if bind and self._owner is None:self._owner=current;self._pid=pid
            if current is not self._owner or pid!=self._pid:raise CPUFenceDenied('wrong_owner')
    def _call(self,fn,*args):
        if self._in_callback:raise CPUFenceDenied('invalid_state')
        self._in_callback=True
        try:return fn(*args)
        finally:self._in_callback=False
    def _now(self):
        try:value=self._call(self._clock)
        except Exception:raise CPUFenceDenied('clock') from None
        if (type(value) not in (float,int) or not math.isfinite(value) or value<0
                or self._last is not None and value<self._last):raise CPUFenceDenied('clock')
        self._last=float(value);return float(value)
    def _burn(self):
        self._pending=None
        if self._phase!='consumed':self._phase='discarded'
        self._deadline=None
        self._publish_status()
    def _check(self):
        if self._scope.binding_sha256!=self._binding:raise CPUFenceDenied('invalid_scope')
        now=self._now()
        if self._total is not None and (now>=self._total or now>=self._deadline):raise CPUFenceDenied('deadline')
        try:
            current=self._call(self._current,self._scope);cancel=self._call(self._cancelled)
        except Exception:raise CPUFenceDenied('stale') from None
        if type(cancel) is not bool or type(current) is not bool:raise CPUFenceDenied('invalid_callback')
        if self._stop.is_set() or cancel:raise CPUFenceDenied('cancelled')
        if not current:raise CPUFenceDenied('stale')
        if self._scope.binding_sha256!=self._binding:raise CPUFenceDenied('invalid_scope')
        # Callbacks can take time; returning at the exact deadline is too late.
        now=self._now()
        if self._total is not None and (now>=self._total or now>=self._deadline):raise CPUFenceDenied('deadline')
    def _phase_to(self,phase):
        now=self._now();budget=PHASE_SECONDS[phase]
        if phase=='generate':budget=min(budget,self._scope.request.budget_ms/1000)
        self._phase=phase;self._deadline=min(self._total,now+budget)
        self._publish_status()
    def admit(self):
        self._owned(bind=True)
        with self._lock:
            if self._phase!='new':raise CPUFenceDenied('invalid_state')
            try:
                self._total=self._now()+TOTAL_SECONDS;self._deadline=self._total;self._phase='authorizing';self._publish_status();self._check()
                if not self._simulated and (self._authorize is None or self._call(self._authorize,self._scope) is not True):raise CPUFenceDenied('not_authorized')
                self._check();self._phase_to('verify');return self.status
            except Exception as error:
                self._burn()
                if isinstance(error,CPUFenceDenied):raise
                raise CPUFenceDenied('not_authorized') from None
    def checkpoint(self):
        self._owned()
        with self._lock:
            if self._phase not in PHASE_SECONDS:raise CPUFenceDenied('invalid_state')
            try:self._check();return self.status
            except Exception:self._burn();raise
    def advance(self):
        self._owned()
        with self._lock:
            try:
                if self._phase not in ('verify','load'):raise CPUFenceDenied('invalid_state')
                self._check();self._phase_to('load' if self._phase=='verify' else 'generate');return self.status
            except Exception:self._burn();raise
    def stage(self,raw):
        self._owned()
        with self._lock:
            try:
                if self._phase!='generate':raise CPUFenceDenied('invalid_state')
                self._check()
                outcome=decode_response(raw,self._scope.request,expected_simulated=self._simulated)
                if outcome.status not in ('completed','no_speech') or not self._simulated and outcome.reported_device!='CPU':raise CPUFenceDenied('protocol')
                self._check();self._pending=outcome;self._phase_to('await_cleanup');return self.status
            except Exception as error:
                self._burn()
                if isinstance(error,CPUFenceDenied):raise
                raise CPUFenceDenied('protocol') from None
    def take(self):
        self._owned()
        with self._lock:
            try:
                if self._phase!='await_cleanup' or self._pending is None:raise CPUFenceDenied('invalid_state')
                self._check()
                if self._call(self._cleanup,self._scope) is not True:raise CPUFenceDenied('cleanup_unverified')
                self._check();outcome=self._pending;self._pending=None;self._phase='committing'
                self._publish_status()
                # The trusted accept callback owns the final atomic session commit.
                # A successful commit may itself advance epoch: no retroactive rejection.
                accepted=self._call(self._accept,self._scope,outcome)
                if accepted is not True:raise CPUFenceDenied('not_accepted')
                self._phase='consumed';self._deadline=None;self._publish_status();return True
            except Exception as error:
                self._burn()
                if isinstance(error,CPUFenceDenied):raise
                raise CPUFenceDenied('not_accepted') from None
