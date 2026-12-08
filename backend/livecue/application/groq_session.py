"""Groq composition/control plane. Real external transport remains disabled."""
from dataclasses import dataclass
from threading import RLock
import math,time,uuid
from .engine_session import EngineSession,SimulationRegistry
from .groq_audio import GroqAudioQueue
from .groq_usage import GroqUsage,AudioLimits,TokenLimits,UsageLimitReached
from .generation_notice import CAUSE_NOTICES
from .session_state_v2 import CloudTransferSnapshot,CloudTransferChanged
from .engine_session import Snapshot
from ..providers.contracts import GenerationCause,Cancellation
from ..domain.engines import EngineSettings,GROQ_LLM_MODELS
from ..providers.groq_stt import GroqSTTProvider,GROQ_STT
from ..providers.groq_llm import GroqLLMProvider,GROQ_LLM
from ..security.credentials import Secret,CredentialError,WindowsCredentialStore
from ..security.policy import (PolicyGate,PolicyDenied,Scope,Purpose,Consent,CostPermission,CostMode,
    BillingEvidence,BillingState,ExternalAuthorization,DataKind,ALL_TEXT)

CONSENT_EXPIRED='전송 허가 시간이 끝났어요 · 다시 시작해 주세요'
# User decision 2026-11-05: pressing Start is the consent. One grant covers a long session;
# it is never renewed mid-session because re-enabling revokes in-flight requests.
START_GRANT_SECONDS=12*3600
LIMIT_NOTICE=CAUSE_NOTICES[GenerationCause.PROVIDER_LIMIT]
SIZE_NOTICE=CAUSE_NOTICES[GenerationCause.REQUEST_TOO_LARGE]
LOCAL_TPM_NOTICE=CAUSE_NOTICES[GenerationCause.LOCAL_LIMIT]


class _Pending:
    def __init__(self,owner,provider,method,args):self._owner=owner;self._provider=provider;self._method=method;self._args=args
    def __repr__(self):return 'PendingGroq(<redacted>)'
    def finish(self):
        args=self._args;self._args=None
        if args is None:raise PolicyDenied('request_consumed')
        self._owner.require_ready()
        capture=self._provider is self._owner.stt
        with self._owner._lock:self._owner._active+=1
        try:
            result=getattr(self._provider,self._method)(*args)
            code=getattr(self._provider,'last_code',None)
            with self._owner._lock:
                if not self._owner._consent_expired and self._owner._enabled:
                    cause=getattr(result,'cause',None)
                    if type(cause) is GenerationCause and cause not in (GenerationCause.MODEL_HOLD,GenerationCause.INPUT_MISSING):
                        self._owner.notice=CAUSE_NOTICES[cause]
                        self._owner._limit_notice=self._owner.notice
                    elif code in ('token_limit_hold','tpm','request_too_large'):
                        self._owner.notice=SIZE_NOTICE if code=='request_too_large' else LOCAL_TPM_NOTICE if code=='tpm' else LIMIT_NOTICE
                        self._owner._limit_notice=self._owner.notice
                    elif code in (None,'model_hold') and self._owner._limit_notice is not None:
                        if self._owner.notice==self._owner._limit_notice:self._owner.notice=''
                        self._owner._limit_notice=None
            # Audit ⑤: only an STT limit ends capture. An LLM limit holds generation and keeps listening.
            if capture and getattr(result,'cause',None) in (GenerationCause.PROVIDER_LIMIT,GenerationCause.RATE_LIMITED):
                for cleanup in tuple(self._owner._capture_limits):cleanup()
            return result
        except UsageLimitReached as error:
            with self._owner._lock:
                if not self._owner._consent_expired and self._owner._enabled:
                    self._owner.notice=self._owner.usage.notice(error)
                    self._owner._limit_notice=self._owner.notice
            if capture:
                self._owner.audio.stop()
                for cleanup in tuple(self._owner._capture_limits):cleanup()
            raise
        finally:
            with self._owner._lock:self._owner._active-=1


class _Guarded:
    simulated=True
    def __init__(self,owner,provider):
        self.owner=owner;self.provider=provider;self.engine=provider.engine
        self.capabilities=getattr(provider,'capabilities',None)
    def _begin(self,method,args):
        self.owner.require_ready()
        if method=='generate' and self.owner.dictation_only:raise PolicyDenied('dictation_llm_disabled')
        return _Pending(self.owner,self.provider,method,args)
    def begin_generate(self,*args):return self._begin('generate',args)
    def begin_transcribe(self,*args):return self._begin('transcribe',args)
    def generate(self,*args):return self.begin_generate(*args).finish()
    def transcribe(self,*args):return self.begin_transcribe(*args).finish()


@dataclass(frozen=True)
class CloudView:
    ready:bool
    cloud_transfer:bool
    masked_key:str
    notice:str
    requests:int
    audio_seconds:float
    tokens:int
    remaining_percent:float
    reset_at:float
    updated_at:float
    epoch:int
    consent_seconds_remaining:int|None=None
    consent_expired:bool=False


class GroqSession:
    def __init__(self,*,store=None,stt=None,llm=None,clock=time.time,external_enabled=False):
        if type(external_enabled) is not bool:raise ValueError('invalid_external_mode')
        self.external_enabled=external_enabled
        self.clock=clock;self.store=store if store is not None else WindowsCredentialStore()
        self._secret=None;self._enabled=False;self._expires=0;self._lock=RLock();self._active=0;self._auth={}
        self._control=RLock();self._consent_expired=False
        self._limit_notice=None
        self._cloud_revision=0;self._cloud_lifetime=Cancellation(1e12,clock)
        self.notice='전송 꺼짐 · 시작을 누르면 켜져요';self._cleanup=[];self._capture_limits=[]
        self.policy=PolicyGate(clock=clock)
        self.usage=GroqUsage({**{m:AudioLimits() for m in ('whisper-large-v3','whisper-large-v3-turbo')},
                              **{m:TokenLimits() for m in GROQ_LLM_MODELS}},clock=clock)
        self.stt=stt if stt is not None else GroqSTTProvider(usage=self.usage)
        self.llm=llm if llm is not None else GroqLLMProvider(usage=self.usage)
        if type(self.stt) is not GroqSTTProvider or type(self.llm) is not GroqLLMProvider:raise ValueError('groq_providers_required')
        self.stt.usage=self.llm.usage=self.usage
        if external_enabled:
            if stt is not None or llm is not None:raise ValueError('external_custom_providers_denied')
            from .groq_external import AppGroqTransport
            # Live STT may retry once within its 5s engine token. LLM's
            # observed 2.786s maximum needs the stage-4 5s HTTP budget.
            self.stt.transport=AppGroqTransport(self,timeout=2.)
            self.llm.transport=AppGroqTransport(self,timeout=5.)
        self.session=EngineSession('groq-'+uuid.uuid4().hex,SimulationRegistry((_Guarded(self,self.stt),),(_Guarded(self,self.llm),)),
                                   EngineSettings(self.stt.settings,self.llm.settings),policy=self.policy)
        self.audio=GroqAudioQueue()
        self.dictation_only=False
    def __repr__(self):return 'GroqSession(<redacted>)'
    def _revoke_if_granted(self):
        # revoke() pauses the session (new epoch). Without a grant there is nothing to stop, and
        # pausing would make the same Start click's resume request stale (first-start bug).
        with self._lock:granted=self._enabled or bool(self._auth)
        if granted:self.revoke()
    def register_key(self,value):
        self._revoke_if_granted()
        with self._lock:self._secret=None
        try:
            secret=Secret(value);self.store.save(secret)
            with self._lock:self._secret=secret
        except Exception:raise CredentialError('credential_write_failed') from None
    def load_key(self):
        self._revoke_if_granted()
        with self._lock:self._secret=None
        try:
            secret=self.store.load()
            if secret is not None and type(secret) is not Secret:raise ValueError()
            with self._lock:self._secret=secret
        except Exception:raise CredentialError('credential_read_failed') from None
    def delete_key(self):
        self.revoke()
        with self._lock:self._secret=None
        try:self.store.delete()
        except Exception:raise CredentialError('credential_delete_failed') from None
    def enable(self,*,user_confirmed=False,free_confirmed=False,zdr_confirmed=False,ttl=1800):
        with self._control:
            return self._enable(user_confirmed=user_confirmed,free_confirmed=free_confirmed,zdr_confirmed=zdr_confirmed,ttl=ttl)
    def _enable(self,*,user_confirmed,free_confirmed,zdr_confirmed,ttl):
        if (user_confirmed is not True or free_confirmed is not True or zdr_confirmed is not True
                or type(ttl) is not int or not 1<=ttl<=START_GRANT_SECONDS):raise PolicyDenied('explicit_free_zdr_consent_required')
        # Revoking pauses the session (new epoch). Only do it when a grant actually exists, so a
        # Start press that grants transfer does not invalidate its own resume request.
        with self._lock:granted=self._enabled or bool(self._auth)
        if granted:self.revoke()
        else:
            with self._lock:self._consent_expired=False
        with self._lock:
            if self._secret is None:raise PolicyDenied('key_required')
        now=int(self.clock());state=self.session.snapshot();auth={}
        if state.closed:raise PolicyDenied('session_closed')
        installed=[]
        try:
            for purpose,settings,kinds,calls in ((Purpose.STT,state.settings.stt,frozenset({DataKind.AUDIO}),2000),
                                               (Purpose.LLM,state.settings.llm,ALL_TEXT,1000)):
                scope=Scope(purpose,'groq','livecue',settings.model,settings.revision,state.session_id,state.config_revision)
                ids=[uuid.uuid4().hex for _ in range(3)]
                for record in (Consent(ids[0],scope,kinds,now,now+ttl,True),
                               CostPermission(ids[1],scope,CostMode.FREE_ONLY,'USD',0,calls,now,now+ttl,True),
                               BillingEvidence(ids[2],scope,BillingState.VERIFIED_FREE,now,now+ttl,'user_confirmed_free_zdr')):
                    installed.append(record)
                    self.policy.install(record)
                auth[purpose.value]=ExternalAuthorization('livecue',*ids,0,'USD')
        except Exception:
            for record in installed:self.policy.revoke(type(record),record.record_id)
            raise
        with self._lock:
            self._auth=auth;self._enabled=True;self._expires=now+ttl;self.notice='';self._renew_cloud_lifetime()
    def has_key(self):
        with self._lock:return self._secret is not None
    def start_by_user(self,*,user_started=False):
        """Start button = consent (free-only limits still apply). Keeps an active grant as is."""
        if user_started is not True:raise PolicyDenied('user_start_required')
        with self._control:
            with self._lock:active=self._enabled and self.clock()<self._expires-60
            if active:return
            return self._enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True,ttl=START_GRANT_SECONDS)
    def require_ready(self):
        state=self.session.snapshot()
        with self._lock:
            if self._secret is None:raise PolicyDenied('key_required')
            if not self._enabled or self.clock()>=self._expires:raise PolicyDenied('consent_required')
            if state.settings!=EngineSettings(self.stt.settings,self.llm.settings):raise PolicyDenied('settings_changed')
    def require_external_running(self):
        self.poll_consent();self.require_ready();state=self.session.snapshot()
        if not self.external_enabled or state.paused or state.closed:raise PolicyDenied('external_start_required')
    def external_credential(self):
        self.require_external_running()
        try:
            secret=self.store.load()
            with self._lock:matches=type(secret) is Secret and self._secret is not None and secret._value==self._secret._value
            if not matches:raise CredentialError('credential_changed')
        except Exception:raise CredentialError('credential_unavailable') from None
        self.require_external_running();return secret
    def external_status(self):
        state=self.view()
        active=any(getattr(p.transport,'active',False) for p in (self.stt,self.llm)) if self.external_enabled else False
        return '전송 중' if state.ready and active else '대기' if state.ready else '꺼짐'
    def authorization(self,kind):
        self.poll_consent()
        self.require_ready()
        with self._lock:return self._auth[kind]
    def revoke(self):
        with self._control:self._revoke()
    def _revoke(self):
        with self._lock:
            self._enabled=False;auth=tuple(self._auth.values());self._auth={}
            self._renew_cloud_lifetime()
            self._consent_expired=False
            self._limit_notice=None
            self.notice='전송 꺼짐 · 시작을 누르면 켜져요'
        for item in auth:
            for kind,record_id in ((Consent,item.consent_id),(CostPermission,item.cost_id),(BillingEvidence,item.billing_id)):
                self.policy.revoke(kind,record_id)
        self.audio.stop();self.session.pause()
        for provider in (self.stt,self.llm):provider.close()
        for cleanup in tuple(self._cleanup):cleanup()
    def poll_consent(self):
        """Existing PC refresh drives expiry; no new timer/thread or renewal."""
        with self._control:
            with self._lock:expired=self._enabled and self.clock()>=self._expires
            if expired:
                self._revoke()
                with self._lock:self._consent_expired=True;self.notice=CONSENT_EXPIRED
    def pause(self):
        self.session.pause();self.interrupt()
    def interrupt(self):
        with self._lock:self._renew_cloud_lifetime()
        self.audio.stop()
        for provider in (self.stt,self.llm):provider.close()
        for cleanup in tuple(self._cleanup):cleanup()
    def close(self):
        self.revoke();self.session.stop();self.policy.close()
        with self._lock:self._secret=None
    def view(self):
        self.poll_consent()
        try:self.require_ready();ready=True
        except PolicyDenied:ready=False
        stt=self.usage.snapshot(self.stt.settings.model);llm=self.usage.snapshot(self.llm.settings.model)
        a=self.usage.limits[self.stt.settings.model];t=self.usage.limits[self.llm.settings.model]
        remaining=min(1-stt['requests_day']/a.rpd,1-stt['audio_seconds_day']/a.asd,
                      1-llm['requests_day']/t.rpd,1-llm['tokens_day']/t.tpd)
        state=self.session.snapshot()
        with self._lock:
            return CloudView(ready and not state.closed,self._cloud_value(state),
                self._secret.masked if self._secret else '미등록',self.notice,
                stt['requests_day']+llm['requests_day'],stt['audio_seconds_day'],llm['tokens_day'],
                max(0.,remaining)*100,min(stt['reset_at'],llm['reset_at']),self.clock(),state.epoch,
                max(0,math.ceil(self._expires-self.clock())) if self._enabled else None,self._consent_expired)

    def _renew_cloud_lifetime(self):
        # Caller holds _lock; no session/policy/cleanup callback under this lock.
        self._cloud_lifetime.cancel();self._cloud_revision=min(self._cloud_revision+1,2**63-1)
        self._cloud_lifetime=Cancellation(self._expires if self._enabled else 1e12,self.clock)

    def _cloud_value(self,state):
        return (self._secret is not None and self._enabled and self.clock()<self._expires
                and state.settings==EngineSettings(self.stt.settings,self.llm.settings) and not state.paused and not state.closed)

    def with_cloud_transfer(self,expected,cancellation,consume):
        """Worker-only metadata fence; no key IO, view, policy mutation or inference.

        Publisher already holds its session fence. Never acquire session while
        holding _lock: revoke takes this lock only before pausing the session.
        """
        if type(expected) is not Snapshot or type(cancellation) is not Cancellation or not callable(consume):raise PolicyDenied('cloud_state_changed')
        if self.session.snapshot()!=expected:raise CloudTransferChanged()
        with self._lock:
            if cancellation.cancelled or self._cloud_lifetime.cancelled:raise CloudTransferChanged()
            return consume(CloudTransferSnapshot(self._cloud_value(expected),self._cloud_revision,self._cloud_lifetime))
