"""Bounded diagnostic snapshots/ACKs, bound to the original scope and nonce.

Observations never authorize an SDK, replace a deadline or commit a result.
The distinct bootstrap below is diagnostic-only, not the spent actual purpose.
"""
from .cpu_execution_protocol import bootstrap, require_bootstrap
from .stt_stream_protocol import nonce
from .whisper_observed_binding import BindingObservation

MAGIC = b'LCOBS2\0\0'
ACK = b'LCACK2\0\0'
FAILED = b'LCERR2\0\0'
BOOT = b'LCODRY2\0'
NORMAL = ('versions_started', 'versions_checked', 'import_started', 'imported',
          'constructor_started', 'loaded', 'generate_started', 'generated',
          'release_started', 'released')
FAILURES = ('versions_failed', 'import_failed', 'constructor_failed', 'generate_failed',
            'release_failed', 'authority_denied', 'external_operation_denied', 'invalid_state')
CODES = (*NORMAL, *FAILURES)
MAX_EVENTS = 16
MAX_SNAPSHOT = 76 + MAX_EVENTS


class ObservationDenied(ValueError):
    def __init__(self):
        super().__init__('invalid_cpu_observation')


def binding_bytes(binding):
    if type(binding) is not str or len(binding) != 64 or any(c not in '0123456789abcdef' for c in binding):
        raise ObservationDenied()
    return bytes.fromhex(binding)


def validate(value):
    if (type(value) is not BindingObservation or type(value.events) is not tuple
            or not 1 <= len(value.events) <= MAX_EVENTS or type(value.simulated) is not bool
            or type(value.telemetry_blocked) is not bool or type(value.external_blocked) is not bool
            or any(type(e) is not str or e not in CODES for e in value.events)
            or value.failure is not None and (type(value.failure) is not str or value.failure not in FAILURES)):
        raise ObservationDenied()
    index = 0
    first_failure = None
    last = None
    releasing = False
    for event in value.events:
        if last == 'released' or last in ('release_failed',) or releasing and last == 'external_operation_denied':
            raise ObservationDenied()
        if event in FAILURES:
            expected = {'versions_failed': 'versions_started', 'import_failed': 'import_started',
                        'constructor_failed': 'constructor_started', 'generate_failed': 'generate_started',
                        'release_failed': 'release_started'}
            if event in expected and last != expected[event]:
                raise ObservationDenied()
            if event == 'invalid_state' and last is not None:
                raise ObservationDenied()
            if first_failure is not None and last != 'release_started':
                raise ObservationDenied()
            first_failure = first_failure or event
        elif first_failure is not None:
            if event == 'release_started' and index >= 5 and not releasing:
                releasing = True
            elif event == 'released' and last == 'release_started':
                pass
            else:
                raise ObservationDenied()
        else:
            if index >= len(NORMAL) or event != NORMAL[index]:
                # A loaded pipeline can be released without generating anything.
                if event == 'release_started' and index == 6:
                    index = 8
                else:
                    raise ObservationDenied()
            releasing = event == 'release_started'
            index += 1
        last = event
    if value.failure != first_failure or value.external_blocked and first_failure is None:
        raise ObservationDenied()
    return value


def snapshot_packet(instance, binding, value):
    validate(value)
    failure = 0 if value.failure is None else CODES.index(value.failure) + 1
    flags = int(value.telemetry_blocked) | (int(value.external_blocked) << 1)
    return (MAGIC + nonce(instance) + binding_bytes(binding)
            + bytes((len(value.events), int(value.simulated), flags, failure))
            + bytes(CODES.index(e) + 1 for e in value.events))


def decode_snapshot(raw, instance, binding):
    if (type(raw) is not bytes or not 77 <= len(raw) <= MAX_SNAPSHOT
            or raw[:72] != MAGIC + nonce(instance) + binding_bytes(binding)
            or raw[72] != len(raw) - 76 or raw[73] not in (0, 1) or raw[74] > 3
            or raw[75] > len(CODES) or any(not 1 <= e <= len(CODES) for e in raw[76:])):
        raise ObservationDenied()
    value = BindingObservation(tuple(CODES[e - 1] for e in raw[76:]),
                               CODES[raw[75] - 1] if raw[75] else None,
                               bool(raw[73]), bool(raw[74] & 1), bool(raw[74] & 2))
    return validate(value)


def ack_packet(instance, binding, count):
    if type(count) is not int or not 1 <= count <= MAX_EVENTS:
        raise ObservationDenied()
    return ACK + nonce(instance) + binding_bytes(binding) + bytes((count,))


def failed_packet(instance, binding):
    return FAILED + nonce(instance) + binding_bytes(binding)


class ObservationTracker:
    def __init__(self, instance, binding, *, expected_simulated):
        nonce(instance)
        binding_bytes(binding)
        if type(expected_simulated) is not bool:
            raise ObservationDenied()
        self.instance = instance
        self.binding = binding
        self.expected_simulated = expected_simulated
        self.latest = None
        self.frames = 0

    def accept(self, raw):
        value = decode_snapshot(raw, self.instance, self.binding)
        if value.simulated is not self.expected_simulated or self.frames >= MAX_EVENTS:
            raise ObservationDenied()
        previous = self.latest
        if previous is not None and (len(value.events) <= len(previous.events)
                or value.events[:len(previous.events)] != previous.events
                or previous.telemetry_blocked and not value.telemetry_blocked
                or previous.external_blocked and not value.external_blocked):
            raise ObservationDenied()
        self.latest = value
        self.frames += 1
        return ack_packet(self.instance, self.binding, len(value.events))


def diagnostic_bootstrap(scope):
    return BOOT + bootstrap('dry', scope)[8:]


def require_diagnostic_bootstrap(raw, source, make_scope):
    if type(raw) is not bytes or raw[:8] != BOOT:
        raise ObservationDenied()
    return require_bootstrap(b'LCDRYP1\0' + raw[8:], 'dry', source, make_scope)
