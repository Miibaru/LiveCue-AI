"""Candidate SDK observation adapter; no SDK imports or native default loader.

Callbacks are trusted composition, not wire-supplied capabilities. This adapter
does not issue approval, replace an owned Job/deadline, or attest native cleanup.
The spent, source-pinned CPU runner deliberately remains unchanged.
"""
from dataclasses import dataclass, replace
import os
import threading

from .whisper_sdk_loader import WhisperLoadPlan, VERSIONS


class TelemetryImportBlocked(ImportError):
    def __init__(self):
        super().__init__('cpu_telemetry_import_blocked')


class CPUOperationBlocked(RuntimeError):
    def __init__(self):
        super().__init__('cpu_external_operation_blocked')


class ObservedBindingDenied(ValueError):
    def __init__(self):
        super().__init__('observed_whisper_binding_denied')


class CPUImportPolicy:
    """Candidate audit hook: optional telemetry behaves as unavailable.

    Socket/process attempts still fail closed, even if a package catches the
    raised exception. Flags contain no import names, paths, bodies or messages.
    This is a Python audit boundary, not a native DLL network sandbox.
    """
    def __init__(self):
        self._telemetry = False
        self._external = False

    @property
    def telemetry_blocked(self):
        return self._telemetry

    @property
    def external_blocked(self):
        return self._external

    def __call__(self, event, args):
        if event == 'import' and args and str(args[0]).split('.')[0] == 'openvino_telemetry':
            self._telemetry = True
            raise TelemetryImportBlocked() from None
        if event.startswith(('socket.', 'subprocess.', 'os.spawn', 'os.exec')) or event in ('os.system', 'os.startfile'):
            self._external = True
            raise CPUOperationBlocked() from None


EVENTS = frozenset({
    'versions_started', 'versions_checked', 'import_started', 'imported',
    'constructor_started', 'loaded', 'generate_started', 'generated',
    'release_started', 'released', 'versions_failed', 'import_failed',
    'constructor_failed', 'generate_failed', 'release_failed', 'authority_denied',
    'external_operation_denied', 'invalid_state',
})


@dataclass(frozen=True)
class BindingObservation:
    events: tuple[str, ...]
    failure: str | None
    simulated: bool
    telemetry_blocked: bool
    external_blocked: bool


class ObservedWhisperBinding:
    """One load/generate/release with bounded, allowlisted status observations.

    For native use an enclosing reviewed runner must supply approved callbacks,
    original cancellation/authority and verified inputs. No such runner is wired
    here. The existing WhisperSDKFactory can wrap this runtime without changes.
    """
    def __init__(self, plan, *, simulated, policy, version_of, import_sdk,
                 release_pipeline, execution_gate=None):
        if (type(plan) is not WhisperLoadPlan or type(simulated) is not bool
                or type(policy) is not CPUImportPolicy
                or any(not callable(fn) for fn in (version_of, import_sdk, release_pipeline))):
            raise ObservedBindingDenied()
        plan.__post_init__()
        self.simulated = simulated
        self._plan = replace(plan)
        self._binding = plan.binding_sha256
        self._policy = policy
        self._version = version_of
        self._import = import_sdk
        self._release = release_pipeline
        self._gate = execution_gate
        self._thread = None
        self._pid = None
        self._state = 'new'
        self._pipeline = None
        self._wrapper = None
        self._events = []
        self._failure = None
        self._lock = threading.RLock()
        self._busy = False

    def observation(self):
        with self._lock:
            return BindingObservation(tuple(self._events), self._failure, self.simulated,
                                      self._policy.telemetry_blocked, self._policy.external_blocked)

    def _event(self, value):
        if value not in EVENTS or len(self._events) >= 16:
            raise ObservedBindingDenied()
        self._events.append(value)

    def _fail(self, code):
        if self._failure is None:
            self._failure = code
        self._event(code)
        raise ObservedBindingDenied() from None

    def _stage_failed(self, code):
        self._fail('external_operation_denied' if self._policy.external_blocked else code)

    def _owned(self):
        if self._thread is not threading.current_thread() or self._pid != os.getpid():
            raise ObservedBindingDenied()

    def _authorized(self):
        if self._policy.external_blocked:
            self._fail('external_operation_denied')
        try:
            self._plan.__post_init__()
            valid = (self._plan.binding_sha256 == self._binding and callable(self._gate)
                     and self._gate(self._plan) is True)
        except Exception:
            valid = False
        if not valid:
            self._fail('authority_denied')

    def load(self, plan):
        with self._lock:
            if self._state != 'new':
                raise ObservedBindingDenied()
            self._state = 'loading'  # consumed before any fallible callback
            self._thread = threading.current_thread()
            self._pid = os.getpid()
            if self._thread is threading.main_thread():
                self._fail('invalid_state')
            try:
                return self._load(plan)
            except Exception:
                if self._pipeline is not None:
                    self._release_owned()
                raise ObservedBindingDenied() from None

    def _load(self, plan):
        if type(plan) is not WhisperLoadPlan or plan.binding_sha256 != self._binding:
            self._fail('authority_denied')
        self._authorized()
        self._event('versions_started')
        try:
            for name, expected in VERSIONS:
                found = self._version(name)
                if type(found) is not str or found != expected:
                    raise ObservedBindingDenied()
        except Exception:
            self._stage_failed('versions_failed')
        self._event('versions_checked')
        self._authorized()
        self._event('import_started')
        try:
            sdk = self._import('openvino_genai')
        except Exception:
            self._stage_failed('import_failed')
        self._event('imported')
        self._authorized()
        self._event('constructor_started')
        try:
            self._pipeline = sdk.WhisperPipeline(self._plan.model_directory, 'CPU')
        except Exception:
            self._stage_failed('constructor_failed')
        self._authorized()
        try:
            if not callable(self._pipeline.generate):
                raise ObservedBindingDenied()
        except Exception:
            self._stage_failed('constructor_failed')
        self._authorized()
        self._state = 'loaded'
        self._wrapper = _ObservedPipeline(self)
        self._event('loaded')
        return self._wrapper

    def _generate(self, values, options):
        with self._lock:
            self._owned()
            if self._state != 'loaded':
                raise ObservedBindingDenied()
            self._state = 'generating'
            self._busy = True
            try:
                self._authorized()
                self._event('generate_started')
                try:
                    result = self._pipeline.generate(values, **options)
                except Exception:
                    self._stage_failed('generate_failed')
                self._authorized()
                self._event('generated')
                self._state = 'generated'
                return result
            finally:
                self._busy = False

    def release(self, wrapper):
        with self._lock:
            self._owned()
            if self._busy or self._state == 'released' or wrapper is not self._wrapper or wrapper is None:
                raise ObservedBindingDenied()
            self._release_owned()

    def _release_owned(self):
        # Cleanup is allowed after authority withdrawal and is never retried.
        pipeline = self._pipeline
        if pipeline is None:
            raise ObservedBindingDenied()
        self._pipeline = None
        self._state = 'released'
        self._event('release_started')
        try:
            self._release(pipeline)
        except Exception:
            self._fail('release_failed')
        if self._policy.external_blocked:
            self._fail('external_operation_denied')
        self._event('released')


class _ObservedPipeline:
    def __init__(self, owner):
        self._owner = owner

    def generate(self, values, **options):
        return self._owner._generate(values, options)
