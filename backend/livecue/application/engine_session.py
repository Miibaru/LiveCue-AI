"""Simulation-only coordinator; cloud-labelled fakes require the common gate.

Synchronous ports run on caller workers, never on a UI thread/event loop. At most
one STT and one LLM call can be in flight, with no internal pending queue/retry.
"""

from dataclasses import dataclass, field, replace
from enum import StrEnum
import math
import re
from threading import RLock
import time

from ..domain.engines import EngineSettings, LLMEngine, LLMSettings, STTEngine, STTSettings, identifier
from ..providers.local import LocalProvider
from ..providers.contracts import (AudioSegment, FileAudioSegment, Cancellation, Identity, LLMReply, STTNoSpeech, GenerationCause,
                                   bounded_text, valid_info, valid_stt_reply)
from ..security.policy import (ALL_TEXT, CallIntent, DataKind, ExternalAuthorization,
                               PolicyDenied, PolicyGate, Purpose, Scope)


class SimulationRegistry:
    """Explicit registration only; unavailable engines do not fall back."""

    def __init__(self, stt=(), llm=()):
        self._stt = self._collect(stt, STTEngine, 'transcribe')
        self._llm = self._collect(llm, LLMEngine, 'generate')

    @staticmethod
    def _collect(providers, engine_type, method):
        entries = {}
        for provider in providers:
            if (getattr(provider, 'simulated', None) is not True
                    or type(getattr(provider, 'engine', None)) is not engine_type
                    or not callable(getattr(provider, method, None)) or provider.engine in entries):
                raise ValueError('Only distinct explicitly simulated providers can be registered')
            entries[provider.engine] = provider
        return entries

    def resolve(self, kind, engine):
        return (self._stt if kind == 'stt' else self._llm).get(engine)

    def is_local(self, provider):
        return False


class LocalEngineRegistry(SimulationRegistry):
    """Explicit registry of audited on-machine engines (subclasses of LocalProvider only)."""

    @staticmethod
    def _collect(providers, engine_type, method):
        entries = {}
        for provider in providers:
            if (not isinstance(provider, LocalProvider) or provider.simulated is not False
                    or provider.local_real is not True
                    or type(getattr(provider, 'engine', None)) is not engine_type
                    or not callable(getattr(provider, method, None)) or provider.engine in entries):
                raise ValueError('Only distinct audited local providers can be registered')
            entries[provider.engine] = provider
        return entries

    def is_local(self, provider):
        return any(provider is p for p in (*self._stt.values(), *self._llm.values()))


@dataclass(frozen=True)
class Snapshot:
    session_id: str
    settings: EngineSettings
    config_revision: int = 1
    context_revision: int = 1
    epoch: int = 1
    paused: bool = True
    closed: bool = False


@dataclass(frozen=True)
class DispatchResult:
    status: str
    code: str
    identity: Identity | None = None
    output: object = field(default=None, repr=False)


class SessionControl(StrEnum):
    RESUME='resume'
    PAUSE='pause'
    STOP='stop'
    SET_STT='set_stt'
    SET_LLM='set_llm'


@dataclass(frozen=True)
class RemoteControlResult:
    status:str
    code:str
    snapshot:Snapshot|None=field(default=None,repr=False)


@dataclass(frozen=True, repr=False)
class _SyntheticCPUProbeLease:
    """In-process handle only; a copy or decoded fields carry no authority."""
    identity: Identity
    cancellation: Cancellation
    settings: STTSettings
    ticket: object


class EngineSession:
    MAX_REQUESTS = 4096
    MAX_REMOTE_CONTROLS = 256  # Plus one reserved terminal STOP attempt.

    def __init__(self, session_id, registry, settings=EngineSettings(), *, clock=time.monotonic, policy=None):
        if (not identifier(session_id, 64) or type(registry) not in (SimulationRegistry, LocalEngineRegistry)
                or type(settings) is not EngineSettings or policy is not None and type(policy) is not PolicyGate):
            raise ValueError('Invalid simulation session')
        self._snapshot = Snapshot(session_id, settings)
        self._registry = registry
        self._clock = clock
        self._policy = policy
        self._lock = RLock()
        self._active = {}
        self._seen = set()
        self._segments = set()
        self._remote_controls = {}
        self._stt_runtime_binding=object() # Opaque runtime identity, never a result/admission authority.
        self._publication_options_binding=object()
        self._synthetic_stt_probe = None
        self._reserved_cpu_probe = None
        self._reserved_cpu_probe_tick = None

    def snapshot(self):
        with self._lock:
            return self._snapshot

    def apply_control(self,action,*,expected,settings=None):
        """Trusted local worker control; compare and mutate under one lock.

        STOP is terminal and wins over stale revisions for this bound session.
        Resume changes simulation state only; no microphone/provider admission.
        This method is not a network authentication or cost-consent interface.
        """
        if (type(action) is not SessionControl or type(expected) is not Snapshot
                or expected.session_id!=self._snapshot.session_id
                or action is SessionControl.SET_STT and type(settings) is not STTSettings
                or action is SessionControl.SET_LLM and type(settings) is not LLMSettings
                or action not in (SessionControl.SET_STT,SessionControl.SET_LLM) and settings is not None):
            raise ValueError('Invalid session control')
        with self._lock:
            if action is SessionControl.STOP:self.stop();return self._snapshot
            if self._snapshot.closed or expected!=self._snapshot:raise ValueError('Stale session control')
            if action is SessionControl.RESUME:return self.resume()
            if action is SessionControl.PAUSE:self.pause();return self._snapshot
            if action is SessionControl.SET_STT:return self.update_stt(settings,expected_revision=expected.config_revision)
            return self.update_llm(settings,expected_revision=expected.config_revision)

    def apply_remote_control(self,request_id,payload_sha256,action,*,expected,settings=None,cancellation,before_commit):
        """Trusted offline dispatcher only; gate -> registry -> session lock.

        before_commit is a bounded permission guard under the caller's registry
        fence, never data from a message. No IO/provider/microphone is started.
        Results are historical ACKs, not the current GUI/session state.
        """
        if (not identifier(request_id,64) or type(payload_sha256) is not str or re.fullmatch('[0-9a-f]{64}',payload_sha256) is None
                or type(action) is not SessionControl or type(expected) is not Snapshot or expected.session_id!=self._snapshot.session_id
                or type(cancellation) is not Cancellation or not callable(before_commit)
                or action is SessionControl.SET_STT and type(settings) is not STTSettings
                or action is SessionControl.SET_LLM and type(settings) is not LLMSettings
                or action not in (SessionControl.SET_STT,SessionControl.SET_LLM) and settings is not None):
            raise ValueError('Invalid remote session control')
        with self._lock:
            def allowed():
                try:return before_commit() is True and not cancellation.cancelled
                except Exception:return False
            if not allowed():raise ValueError('Remote control permission unavailable')
            old=self._remote_controls.get(request_id)
            if old is not None:
                if old[0]!=payload_sha256:raise ValueError('Remote request identity conflict')
                return old[1]
            count=len(self._remote_controls)
            if count>=self.MAX_REMOTE_CONTROLS and (action is not SessionControl.STOP or count>=self.MAX_REMOTE_CONTROLS+1):
                raise ValueError('Remote control capacity reached')
            result=RemoteControlResult('unconfirmed','remote_control_outcome_unconfirmed')
            self._remote_controls[request_id]=(payload_sha256,result)
            if action is not SessionControl.STOP and (self._snapshot.closed or self._snapshot!=expected):
                result=RemoteControlResult('rejected','stale_or_closed_remote_control')
            elif not allowed():
                result=RemoteControlResult('discarded','cancelled_or_revoked_remote_control')
            else:
                try:
                    state=self.apply_control(action,expected=expected,settings=settings)
                    result=RemoteControlResult('completed','remote_simulated_control_applied',state)
                except Exception:
                    # Even an exception after mutation must never trigger replay.
                    result=RemoteControlResult('unconfirmed','remote_control_outcome_unconfirmed')
            self._remote_controls[request_id]=(payload_sha256,result)
            return result

    def _invalidate(self, **changes):
        self._stt_runtime_binding=object()
        for _, token in self._active.values():
            token.cancel()
        self._snapshot = replace(self._snapshot, epoch=self._snapshot.epoch + 1, paused=True, **changes)

    def resume(self):
        # Explicit caller action; this does not open a microphone.
        with self._lock:
            if self._snapshot.closed:
                raise ValueError('Session is closed')
            if self._snapshot.paused:
                self._stt_runtime_binding=object()
                self._snapshot = replace(self._snapshot, paused=False, epoch=self._snapshot.epoch + 1)
            return self._snapshot

    def pause(self):
        with self._lock:
            if not self._snapshot.closed:
                self._invalidate()

    def stop(self):
        with self._lock:
            if not self._snapshot.closed:
                self._invalidate(closed=True)

    def update_stt(self, settings, *, expected_revision):
        return self._update('stt', settings, expected_revision)

    def update_llm(self, settings, *, expected_revision):
        return self._update('llm', settings, expected_revision)

    def _update(self, kind, settings, expected_revision):
        if type(settings) is not (STTSettings if kind == 'stt' else LLMSettings):
            raise ValueError('Wrong engine settings type')
        with self._lock:
            state = self._snapshot
            if state.closed or type(expected_revision) is not int or state.config_revision != expected_revision:
                raise ValueError('Stale or closed settings update')
            if getattr(state.settings, kind) != settings:
                self._invalidate(settings=replace(state.settings, **{kind: settings}), config_revision=state.config_revision + 1)
            return self._snapshot

    def update_context(self, *, expected_revision):
        with self._lock:
            state = self._snapshot
            if state.closed or type(expected_revision) is not int or state.context_revision != expected_revision:
                raise ValueError('Stale or closed context update')
            self._invalidate(context_revision=state.context_revision + 1)
            return self._snapshot

    def cancel(self, kind, request_id):
        with self._lock:
            active = self._active.get(kind)
            if active and active[0].request_id == request_id:
                active[1].cancel()
                return True
            # A capture may publish its ID just before dispatch registers it.
            # Remember pre-admission STT cancellation in bounded request history.
            if kind=='stt' and identifier(request_id,64) and len(self._seen)<self.MAX_REQUESTS:
                self._seen.add((kind,request_id))
            return False

    def is_current(self, identity):
        with self._lock:
            state = self._snapshot
            return (type(identity) is Identity and not state.paused and not state.closed
                    and (identity.session_id, identity.config_revision, identity.context_revision, identity.epoch)
                    == (state.session_id, state.config_revision, state.context_revision, state.epoch))

    def _stt_runtime_key(self,identity):
        """Trusted provider runtime binding, issued only from a current result identity."""
        with self._lock:
            if not self.is_current(identity):raise ValueError('Stale STT runtime request')
            return self._stt_runtime_binding

    def is_stt_runtime_current(self,binding):
        """Native reuse only. Result admission still uses full revision/epoch.

        Manual edits/STOP/pause/settings/resume replace the opaque binding.
        Only an owned confirmed-STT context transaction preserves it.
        """
        with self._lock:
            state=self._snapshot
            return binding is self._stt_runtime_binding and not state.paused and not state.closed

    def _commit_confirmed_stt_context(self,identity,cancellation,commit):
        """Trusted workflow metadata transaction, never raw caller/model input.

        An owned transcript handoff must validate its one-shot receipt first.
        No active STT can race this append. Generation results are invalidated
        by context and active LLM cancellation; no implicit resume occurs.
        """
        if type(cancellation) is not Cancellation or not callable(commit):raise ValueError('Invalid STT handoff')
        with self._lock:
            if (cancellation.cancelled or not self.is_current(identity) or 'stt' in self._active
                    or self._snapshot.context_revision>=2**31-1):return False
            commit()
            active=self._active.get('llm')
            if active is not None:active[1].cancel()
            self._snapshot=replace(self._snapshot,context_revision=self._snapshot.context_revision+1,epoch=self._snapshot.epoch+1)
            return self._snapshot

    def _reserve_local_process_probe(self, request_id, expected, cancellation, admit):
        """Trusted synthetic bridge only; callback is bounded metadata admission.

        Shares the LLM slot/identity history/cancellation with normal dispatch.
        This never resolves or calls a provider, model, microphone or network.
        """
        if (not identifier(request_id,64) or type(expected) is not Snapshot
                or type(cancellation) is not Cancellation or not callable(admit)):
            raise ValueError('Invalid synthetic process reservation')
        with self._lock:
            state=self._snapshot
            if (state.closed or state.paused or state!=expected or cancellation.cancelled
                    or state.settings.llm.provider is not LLMEngine.LLAMA_CPP_GEMMA
                    or 'llm' in self._active or ('llm',request_id) in self._seen
                    or len(self._seen)>=self.MAX_REQUESTS):
                raise ValueError('Synthetic process reservation unavailable')
            identity=Identity(state.session_id,state.config_revision,state.context_revision,state.epoch,request_id)
            self._active['llm']=(identity,cancellation)
            self._seen.add(('llm',request_id))
            try:return identity,admit(identity)
            except Exception:
                self._active.pop('llm',None)
                raise

    def _release_local_process_probe(self, identity, cancellation):
        """Release only this exact issued reservation; never another dispatch."""
        with self._lock:
            active=self._active.get('llm')
            if active and active[0] is identity and active[1] is cancellation:
                self._active.pop('llm',None)
                return True
            return False

    def transcribe(self, request_id, segment, *, snapshot, authorization=None):
        return self._dispatch('stt', request_id, segment, snapshot, authorization)

    def _active_stt_probe_matches(self, identity, cancellation, settings):
        active = self._active.get('stt')
        return (active is not None and active[0] is identity and active[1] is cancellation
                and type(cancellation) is Cancellation and not cancellation.cancelled
                and self.is_current(identity) and type(settings) is STTSettings
                and settings == self._snapshot.settings.stt
                and settings.provider is STTEngine.OPENVINO_WHISPER and settings.device == 'CPU')

    def _begin_synthetic_stt_probe(self, identity, cancellation, settings):
        """Trusted fake-only provider bridge; retain this exact dispatch/token.

        This neither reserves an engine slot nor issues actual SDK permission.
        Only a normal active STT dispatch can obtain the one-shot receipt.
        """
        with self._lock:
            if (self._synthetic_stt_probe is not None
                    or not self._active_stt_probe_matches(identity, cancellation, settings)):
                raise ValueError('Original active CPU STT dispatch required')
            ticket = object()
            self._synthetic_stt_probe = (ticket, identity, cancellation, settings, False)
            return ticket

    def _synthetic_stt_probe_current(self, ticket, identity, cancellation):
        with self._lock:
            row = self._synthetic_stt_probe
            return (row is not None and row[0] is ticket and row[1] is identity
                    and row[2] is cancellation and not row[4]
                    and self._active_stt_probe_matches(identity, cancellation, row[3]))

    def _commit_synthetic_stt_probe(self, ticket, identity, cancellation, commit):
        """One-shot bounded metadata commit under the original session lock.

        Burn before calling trusted code, including when that code raises.
        Native cleanup and outcome validation must finish before this method.
        """
        if not callable(commit):raise ValueError('Trusted metadata commit required')
        with self._lock:
            if not self._synthetic_stt_probe_current(ticket, identity, cancellation):return False
            row = self._synthetic_stt_probe
            self._synthetic_stt_probe = (*row[:4], True)
            commit()
            return True

    def _end_synthetic_stt_probe(self, ticket, identity, cancellation):
        with self._lock:
            row = self._synthetic_stt_probe
            if row is not None and row[0] is ticket and row[1] is identity and row[2] is cancellation:
                # Keep a terminal receipt until this dispatch releases its slot;
                # ending a receipt must not mint a second ticket for one call.
                self._synthetic_stt_probe = (*row[:4], True)
                return True
            return False

    def _reserve_synthetic_cpu_probe(self, request_id, expected):
        """Fixed sixty-second fake preflight lifetime, separate from STT's 5s.

        Shares the normal STT slot and request history. No provider is resolved,
        no worker/model/microphone/network is started, and no real SDK execution
        permission is issued. The owner must release this exact lease in finally.
        """
        if not identifier(request_id,64) or type(expected) is not Snapshot:
            raise ValueError('Invalid synthetic CPU probe reservation')
        with self._lock:
            state=self._snapshot
            if (state.closed or state.paused or expected!=state
                    or state.settings.stt!=STTSettings(device='CPU')
                    or 'stt' in self._active or self._reserved_cpu_probe is not None
                    or self._synthetic_stt_probe is not None or ('stt',request_id) in self._seen
                    or len(self._seen)>=self.MAX_REQUESTS):
                raise ValueError('Synthetic CPU probe reservation unavailable')
            now=self._clock()
            if type(now) not in (int,float) or not math.isfinite(now) or now<0:
                raise ValueError('Invalid synthetic CPU probe clock')
            deadline=now+60
            if not math.isfinite(deadline) or deadline<=now:
                raise ValueError('Invalid synthetic CPU probe deadline')
            identity=Identity(state.session_id,state.config_revision,state.context_revision,state.epoch,request_id)
            token=Cancellation(deadline,self._clock)
            self._seen.add(('stt',request_id));self._active['stt']=(identity,token)
            try:
                ticket=self._begin_synthetic_stt_probe(identity,token,state.settings.stt)
                lease=_SyntheticCPUProbeLease(identity,token,state.settings.stt,ticket)
                self._reserved_cpu_probe=lease;self._reserved_cpu_probe_tick=now
                return lease
            except Exception:
                token.cancel();self._active.pop('stt',None);self._synthetic_stt_probe=None
                raise

    def _reserved_cpu_probe_current(self, lease):
        with self._lock:
            if lease is not self._reserved_cpu_probe or type(lease) is not _SyntheticCPUProbeLease:return False
            try:
                now=self._clock()
                if (type(now) not in (int,float) or not math.isfinite(now)
                        or now<self._reserved_cpu_probe_tick or now>=lease.cancellation._deadline):
                    raise ValueError('Invalid or expired probe clock')
                self._reserved_cpu_probe_tick=now
                return self._synthetic_stt_probe_current(lease.ticket,lease.identity,lease.cancellation)
            except Exception:
                lease.cancellation.cancel();return False

    def _commit_reserved_cpu_probe(self, lease, commit):
        """Trusted bounded metadata only, after source/result/native validation."""
        if not callable(commit):raise ValueError('Trusted metadata commit required')
        with self._lock:
            if not self._reserved_cpu_probe_current(lease):return False
            return self._commit_synthetic_stt_probe(lease.ticket,lease.identity,lease.cancellation,commit)

    def _release_reserved_cpu_probe(self, lease):
        """Signal and release only the exact reservation; never a later request."""
        with self._lock:
            if lease is not self._reserved_cpu_probe or type(lease) is not _SyntheticCPUProbeLease:return False
            active=self._active.get('stt')
            if active is None or active[0] is not lease.identity or active[1] is not lease.cancellation:return False
            lease.cancellation.cancel()
            self._end_synthetic_stt_probe(lease.ticket,lease.identity,lease.cancellation)
            self._synthetic_stt_probe=None;self._reserved_cpu_probe=None;self._reserved_cpu_probe_tick=None
            self._active.pop('stt',None)
            return True

    def commit_if_current(self, identity, cancellation, commit):
        """Caller-worker persistence fence; stop/settings share this lock.

        Only trusted, bounded local persistence callbacks belong here. Parsing,
        validation, model work and network calls must finish before this fence.
        """
        if type(cancellation) is not Cancellation or not callable(commit):
            raise ValueError('Invalid persistence fence')
        with self._lock:
            if cancellation.cancelled or not self.is_current(identity):
                return False
            commit()
            return True

    def generate(self, request_id, payload, *, snapshot, authorization=None):
        return self._dispatch('llm', request_id, payload, snapshot, authorization)

    def cancel_local_calls(self,expected):
        """Trusted mobile revocation: cancel local work without changing state."""
        with self._lock:
            if type(expected) is not Snapshot or expected!=self._snapshot:return
            for kind,(identity,token) in self._active.items():
                provider=self._registry.resolve(kind,getattr(expected.settings,kind).provider)
                if self._registry.is_local(provider):token.cancel()

    def commit_local_if_current(self, snapshot, cancellation, commit):
        """Worker-only local storage fence, also while inference is paused.

        Stop/settings/context changes serialize after a commit already holding
        this lock. Trusted bounded storage only; never model/network/UI work.
        This issues no inference, microphone, selection or cloud permission.
        """
        if type(snapshot) is not Snapshot or type(cancellation) is not Cancellation or not callable(commit):
            raise ValueError('Invalid local storage fence')
        with self._lock:
            if cancellation.cancelled or self._snapshot.closed or self._snapshot != snapshot:
                return False
            commit()
            return True

    def _commit_completed_publication(self,binding,cancellation,commit):
        """Owned completed-card bytes only; confirmed STT alone preserves binding.

        Pause/STOP/settings/manual context changes rotate the opaque binding.
        This is not a new inference or storage permission.
        """
        with self._lock:
            if cancellation.cancelled or not self._completed_publication_current(binding):return False
            commit();return True
    def _completed_publication_key(self,identity):
        with self._lock:return self._stt_runtime_key(identity),self._publication_options_binding
    def _completed_publication_current(self,binding):
        with self._lock:
            return (type(binding) is tuple and len(binding)==2 and binding[1] is self._publication_options_binding
                and self.is_stt_runtime_current(binding[0]))
    def _cancel_completed_publications(self):
        with self._lock:self._publication_options_binding=object()

    def _dispatch(self, kind, request_id, data, expected, authorization):
        if (not identifier(request_id, 64) or type(expected) is not Snapshot
                or kind == 'stt' and (type(data) not in (AudioSegment,FileAudioSegment) or type(data) is FileAudioSegment and expected.settings.stt.provider is not STTEngine.GROQ)
                or kind == 'llm' and not bounded_text(data, 65536)):
            return DispatchResult('rejected', 'invalid_input')
        with self._lock:
            state = self._snapshot
            if state.closed or state.paused:
                return DispatchResult('rejected', 'not_running')
            if expected != state:
                return DispatchResult('discarded', 'stale_snapshot')
            if kind in self._active:
                return DispatchResult('rejected', 'busy')
            if (kind, request_id) in self._seen or kind == 'stt' and data.segment_id in self._segments:
                return DispatchResult('rejected', 'duplicate')
            if len(self._seen) >= self.MAX_REQUESTS:
                return DispatchResult('rejected', 'session_request_limit')
            settings = getattr(state.settings, kind)
            provider = self._registry.resolve(kind, settings.provider)
            if provider is None:
                return DispatchResult('unavailable', 'provider_unavailable')
            local = self._registry.is_local(provider)
            if getattr(provider, 'simulated', None) is not True and not local:
                return DispatchResult('unavailable', 'live_provider_disabled')
            identity = Identity(state.session_id, state.config_revision, state.context_revision, state.epoch, request_id)
            token = Cancellation(self._clock() + (125 if kind=='stt' and type(data) is FileAudioSegment else 5 if kind == 'stt' else 180), self._clock)
            self._active[kind] = (identity, token)
            self._seen.add((kind, request_id))
            if kind == 'stt':
                self._segments.add(data.segment_id)
        permit = None
        policy_code = None
        policy_finished = True
        try:
            try:
                external = settings.provider in (STTEngine.GEMINI_LIVE, LLMEngine.GEMINI,STTEngine.GROQ,LLMEngine.GROQ)
                if external:
                    if self._policy is None or type(authorization) is not ExternalAuthorization:
                        raise PolicyDenied('external_policy_required')
                    scope = Scope(Purpose(kind), settings.provider.value, authorization.project, settings.model,
                                  settings.revision, identity.session_id, identity.config_revision)
                    # Opaque LLM strings conservatively require every text category.
                    intent = CallIntent(scope, identity, frozenset({DataKind.AUDIO}) if kind == 'stt' else ALL_TEXT, authorization)
                    permit = self._policy.reserve(intent, token)

                    def admit():
                        # Lock order is gate -> session. Stop/settings never take the
                        # gate lock while holding the session lock.
                        with self._lock:
                            if token.cancelled or not self.is_current(identity):
                                raise PolicyDenied('cancelled_or_stale')
                            method = getattr(provider, 'begin_transcribe' if kind == 'stt' else 'begin_generate', None)
                            if not callable(method):
                                raise PolicyDenied('nonblocking_admission_required')
                            return method(settings, identity, data, token)

                    output = self._policy.begin(permit, admit).finish()
                elif kind == 'stt':
                    output = provider.transcribe(settings, identity, data, token)
                else:
                    output = provider.generate(settings, identity, data, token)
                if kind == 'stt':
                    valid = valid_stt_reply(output, settings, data, provider.capabilities, local=local)
                else:
                    valid = (type(output) is LLMReply and valid_info(output.info, settings, local=local)
                             and bounded_text(output.raw_json, 16384)
                             and (output.cause is None or settings.provider is LLMEngine.GROQ and type(output.cause) is GenerationCause))
                failed = False
            except PolicyDenied as exc:
                policy_code = exc.code
                output = None
                valid = False
                failed = False
            except Exception:
                # No exception text/input/response is copied into diagnostics.
                output = None
                valid = False
                failed = True
            finally:
                if permit is not None:
                    try:
                        policy_finished = self._policy.finish(permit)
                        if not policy_finished:
                            self._policy.abort(permit)
                    except PolicyDenied as exc:
                        policy_finished = False
                        policy_code = exc.code
                        token.cancel()
            with self._lock:
                if policy_code == 'policy_storage_unavailable':
                    return DispatchResult('denied', policy_code, identity)
                if token.cancelled or not policy_finished or not self.is_current(identity):
                    return DispatchResult('discarded', 'cancelled_or_stale', identity)
                if policy_code:
                    return DispatchResult('denied', policy_code, identity)
                if failed:
                    return DispatchResult('error', 'provider_failed', identity)
                if not valid:
                    return DispatchResult('rejected', 'invalid_provider_reply', identity)
                if kind == 'llm' and output.cause is not None:
                    # Groq-owned causes stop before a failure-shaped legacy hold can enter the
                    # interview/presentation validators and be mistaken for missing evidence.
                    status='held' if output.cause in (GenerationCause.MODEL_HOLD,GenerationCause.INPUT_MISSING) else 'rejected'
                    return DispatchResult(status,output.cause.value,identity)
                # Envelope validation only: raw generation still needs v2 grounding
                # checks and a final UI/storage revision check at delivery time.
                if kind == 'stt' and type(output) is STTNoSpeech:
                    return DispatchResult('no_speech', 'local_no_speech' if local else 'simulated_no_speech', identity, output)
                return DispatchResult('completed', 'local_envelope_valid' if local else 'simulated_envelope_valid', identity, output)
        finally:
            with self._lock:
                probe = self._synthetic_stt_probe
                if (kind == 'stt' and probe is not None
                        and probe[1] is identity and probe[2] is token):
                    self._synthetic_stt_probe = None
                self._active.pop(kind, None)
