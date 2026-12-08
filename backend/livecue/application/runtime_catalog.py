"""Explicit runtime selection/registration; actual execution remains disabled.

Selections and descriptors are secret-free data, never activation authority.
Only trusted Python composition registers simulation objects. No factory import,
receipt/ledger access, SDK, network, provider call or implicit resume is performed.
"""
from dataclasses import dataclass,field
from enum import StrEnum
import hashlib,json,threading
from uuid import uuid4
from .engine_session import EngineSession,SimulationRegistry
from ..domain.engines import STTEngine,LLMEngine,STTSettings,LLMSettings,EngineSettings,identifier

class RuntimeMode(StrEnum):
    SIMULATION='simulation'
    LOCAL='local'
    CLOUD='cloud'

class RuntimeUnavailable(ValueError):
    def __init__(self,code='not_configured'):
        self.code=code if code in {'invalid','actual_disabled','not_configured','registration','duplicate','bound','closed','limit','stale'} else 'invalid'
        super().__init__('runtime_'+self.code)

@dataclass(frozen=True)
class RuntimeSelection:
    stt:RuntimeMode=RuntimeMode.LOCAL
    llm:RuntimeMode=RuntimeMode.LOCAL
    def __post_init__(self):
        if type(self.stt) is not RuntimeMode or type(self.llm) is not RuntimeMode:raise RuntimeUnavailable('invalid')
    def to_dict(self):
        self.__post_init__();return dict(v=1,stt=self.stt.value,llm=self.llm.value)
    @classmethod
    def from_dict(cls,value):
        try:
            if type(value) is not dict or set(value)!={'v','stt','llm'} or type(value['v']) is not int or value['v']!=1:raise ValueError()
            if type(value['stt']) is not str or type(value['llm']) is not str:raise ValueError()
            return cls(RuntimeMode(value['stt']),RuntimeMode(value['llm']))
        except (ValueError,TypeError,KeyError):raise RuntimeUnavailable('invalid') from None

def _copy_settings(value):
    if type(value) not in (STTSettings,LLMSettings):raise RuntimeUnavailable('invalid')
    try:
        value.__post_init__()
        return type(value)(value.provider,value.model,value.revision,value.device)
    except Exception:raise RuntimeUnavailable('invalid') from None

@dataclass(frozen=True)
class RuntimeSpec:
    kind:str
    mode:RuntimeMode
    settings:object=field(repr=False)
    def __post_init__(self):
        if type(self.kind) is not str or self.kind not in ('stt','llm') or type(self.mode) is not RuntimeMode:raise RuntimeUnavailable('invalid')
        settings=_copy_settings(self.settings)
        if type(settings) is not (STTSettings if self.kind=='stt' else LLMSettings):raise RuntimeUnavailable('invalid')
        external=settings.provider in (STTEngine.GEMINI_LIVE,LLMEngine.GEMINI)
        if self.mode is not RuntimeMode.SIMULATION and external!=(self.mode is RuntimeMode.CLOUD):raise RuntimeUnavailable('invalid')
    @property
    def binding_sha256(self):
        self.__post_init__();s=self.settings
        return hashlib.sha256(json.dumps([self.kind,self.mode.value,s.provider.value,s.model,s.revision,s.device],separators=(',',':')).encode()).hexdigest()
    def capture(self):return RuntimeSpec(self.kind,self.mode,_copy_settings(self.settings))

@dataclass(frozen=True,repr=False)
class _Registration:
    nonce:object=field(default_factory=object)

@dataclass(repr=False)
class _Entry:
    registration:object
    registration_id:str
    spec:RuntimeSpec
    fingerprint:str
    provider:object
    close_signal:object=None
    revoked:bool=False
    bound:bool=False

@dataclass(frozen=True)
class RuntimeProvenance:
    """Display metadata only. Copying/serializing it cannot register a runtime."""
    session_id:str
    kind:str
    mode:RuntimeMode
    registration_id:str
    spec_sha256:str
    provider:str
    model:str
    revision:str
    configured_device:str
    actual_device:str='simulated'
    simulated:bool=True

class SimulationComposition:
    def __init__(self,catalog,session,entries):
        self._catalog=catalog;self._session=session;self._entries=entries
        self._closed=False;self._close_signals_verified=None
    @property
    def session(self):return self._session
    def provenance(self,kind):return self._catalog._provenance(self,kind)
    def close(self):return self._catalog._close(self)
    def status(self):
        return dict(closed=self._closed,close_signals_verified=self._close_signals_verified,
            cleanup_attested=False) # owner.wait_closed/native audit are separate evidence.

class RuntimeCatalog:
    MAX_REGISTRATIONS=16
    MAX_COMPOSITIONS=64
    def __init__(self):
        self._lock=threading.RLock();self._entries={};self._keys={};self._compositions=[]
    def _key(self,spec):return spec.kind,spec.settings.provider,spec.mode
    def _valid(self,entry):
        try:
            return (not entry.revoked and entry.spec.binding_sha256==entry.fingerprint
                and getattr(entry.provider,'simulated',None) is True
                and type(entry.provider.engine) is type(entry.spec.settings.provider)
                and entry.provider.engine is entry.spec.settings.provider
                and callable(getattr(entry.provider,'transcribe' if entry.spec.kind=='stt' else 'generate',None)))
        except Exception:return False
    def register_simulation(self,spec,provider,*,synthetic_confirmed=False,close_signal=None):
        if synthetic_confirmed is not True or type(spec) is not RuntimeSpec:raise RuntimeUnavailable('registration')
        if close_signal is not None and not callable(close_signal):raise RuntimeUnavailable('registration')
        captured=spec.capture()
        if captured.mode is not RuntimeMode.SIMULATION:raise RuntimeUnavailable('actual_disabled')
        token=_Registration();entry=_Entry(token,uuid4().hex,captured,captured.binding_sha256,provider,close_signal)
        if not self._valid(entry):raise RuntimeUnavailable('registration')
        with self._lock:
            key=self._key(captured)
            if key in self._keys:raise RuntimeUnavailable('duplicate')
            if len(self._entries)>=self.MAX_REGISTRATIONS:raise RuntimeUnavailable('limit')
            self._entries[id(token)]=entry;self._keys[key]=entry
        return token
    def availability(self,spec):
        if type(spec) is not RuntimeSpec:raise RuntimeUnavailable('invalid')
        spec=spec.capture()
        if spec.mode is not RuntimeMode.SIMULATION:
            return dict(kind=spec.kind,mode=spec.mode.value,executable=False,reason='actual_disabled')
        with self._lock:
            entry=self._keys.get(self._key(spec))
            ready=entry is not None and self._valid(entry) and entry.fingerprint==spec.binding_sha256 and not entry.bound
            return dict(kind=spec.kind,mode=spec.mode.value,executable=ready,reason='ready' if ready else 'not_configured')
    def compose(self,session_id,settings=EngineSettings(),selection=RuntimeSelection(),*,policy=None,enabled=frozenset({'stt','llm'})):
        if not identifier(session_id,64) or type(settings) is not EngineSettings or type(selection) is not RuntimeSelection:raise RuntimeUnavailable('invalid')
        if type(enabled) is not frozenset or not enabled<=frozenset({'stt','llm'}):raise RuntimeUnavailable('invalid')
        selection.__post_init__();settings.__post_init__()
        specs=[RuntimeSpec(k,getattr(selection,k),getattr(settings,k)).capture() for k in ('stt','llm')]
        # Neither an actual-labelled provider nor its declaration is execution authority.
        if any(s.mode is not RuntimeMode.SIMULATION for s in specs):raise RuntimeUnavailable('actual_disabled')
        with self._lock:
            if len(self._compositions)>=self.MAX_COMPOSITIONS:raise RuntimeUnavailable('limit')
            entries=[]
            for spec in specs:
                if spec.kind not in enabled:entries.append(None);continue
                entry=self._keys.get(self._key(spec))
                if entry is None or not self._valid(entry) or entry.fingerprint!=spec.binding_sha256:raise RuntimeUnavailable('not_configured')
                if entry.bound:raise RuntimeUnavailable('bound')
                entries.append(entry)
            registry=SimulationRegistry((entries[0].provider,) if entries[0] is not None else (),
                (entries[1].provider,) if entries[1] is not None else ())
            copied=EngineSettings(specs[0].settings,specs[1].settings)
            session=EngineSession(session_id,registry,copied,policy=policy)
            composition=SimulationComposition(self,session,tuple(entries))
            # Registration is single-owner even if a later metadata bind fails.
            for entry in entries:
                if entry is not None:entry.bound=True
            self._compositions.append(composition)
            bound=[]
            try:
                for entry in entries:
                    if entry is None:continue
                    bind=getattr(entry.provider,'bind_session',None)
                    if bind is not None:
                        if not callable(bind):raise RuntimeUnavailable('registration')
                        bind(session)
                    bound.append(entry)
            except Exception:
                # A failed bind can mean the provider belongs to a different
                # session. Never close it unless this composition bound it.
                self._stop(composition,close_entries=tuple(bound))
                composition._close_signals_verified=False
                raise RuntimeUnavailable('registration') from None
            return composition
    def _stop(self,composition,*,close_entries=None):
        # Lock order is catalog -> session; SimulationRegistry.resolve never calls catalog.
        composition._closed=True;composition.session.stop()
        signalled=True
        for entry in composition._entries if close_entries is None else close_entries:
            if entry is None:continue
            try:
                close=entry.close_signal if entry.close_signal is not None else getattr(entry.provider,'close',None)
                if close is not None:
                    if not callable(close):raise ValueError()
                    close()
            except Exception:signalled=False
        composition._close_signals_verified=signalled
    def revoke(self,registration):
        with self._lock:
            entry=self._entries.get(id(registration))
            if type(registration) is not _Registration or entry is None or entry.registration is not registration:raise RuntimeUnavailable('registration')
            if entry.revoked:return False
            entry.revoked=True
            for composition in self._compositions:
                if any(e is entry for e in composition._entries) and not composition._closed:self._stop(composition)
            return True
    def _close(self,composition):
        with self._lock:
            if not any(c is composition for c in self._compositions):raise RuntimeUnavailable('registration')
            if composition._closed:return False
            self._stop(composition);return True
    def _provenance(self,composition,kind):
        with self._lock:
            if type(kind) is not str or kind not in ('stt','llm'):raise RuntimeUnavailable('invalid')
            if not any(c is composition for c in self._compositions):raise RuntimeUnavailable('registration')
            state=composition.session.snapshot()
            if composition._closed or state.closed:raise RuntimeUnavailable('closed')
            entry=composition._entries[0 if kind=='stt' else 1]
            if entry is None:raise RuntimeUnavailable('not_configured')
            if not self._valid(entry) or getattr(state.settings,kind)!=entry.spec.settings:raise RuntimeUnavailable('stale')
            s=entry.spec.settings
            return RuntimeProvenance(state.session_id,kind,RuntimeMode.SIMULATION,entry.registration_id,entry.fingerprint,
                s.provider.value,s.model,s.revision,s.device)
