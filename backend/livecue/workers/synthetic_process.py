"""Owned synthetic process lifecycle. UI methods perform metadata work only.

This transport is deliberately not an OS sandbox or a real model adapter.
"""
import base64
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
import os
from pathlib import Path
import queue
import subprocess
import sys
from threading import Event, Lock, Thread, current_thread
import time
import uuid
from . import grounded_protocol
from .process_protocol import (ProcessContext, MAX_PAYLOAD, ProcessProtocolError,
                               identifier, integer, read_frame, write_frame)


class ProcessWorkerDenied(ValueError):
    def __init__(self): super().__init__('synthetic_process_unavailable')


class SyntheticOperation(Enum):
    HASH = 'hash'
    GROUNDED = 'grounded'


class SyntheticFault(Enum):
    NONE = 'none'
    IGNORE_CANCEL = 'ignore_cancel'
    STALL = 'stall'
    CRASH = 'crash'
    BAD_INSTANCE = 'bad_instance'
    OVERSIZED = 'oversized'
    BAD_GROUNDING = 'bad_grounding'


@dataclass(frozen=True)
class ProcessTicket:
    instance: str
    sequence: int
    context: ProcessContext
    request_id: str
    deadline_ns: int


@dataclass(frozen=True)
class ProcessOutcome:
    ticket: ProcessTicket
    status: str
    code: str
    digest: str | None = field(default=None, repr=False)
    size: int = 0
    response: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ProcessWorkerView:
    started: bool
    ready: bool
    busy: bool
    closing: bool
    supervisor_alive: bool
    child_alive_observed: bool
    observed_at: float
    observation_fresh: bool
    pid: int | None
    exit_code: int | None
    child_exit_confirmed: bool
    cleanup_confirmed: bool
    io_threads_alive: bool
    active_stage: str | None
    error_code: str | None
    forced: bool
    sdk_free: bool
    env_keys: tuple[str, ...]
    results_pending: int
    operation: str = 'hash'


@dataclass
class _Job:
    ticket: ProcessTicket
    payload: bytes = field(repr=False)
    deadline_ns: int
    delay_ms: int
    stage: str = 'queued'
    reason: str | None = None
    cancel_at: float | None = None
    cancel_sent: bool = False


class SyntheticProcessWorker:
    MAX_RESULTS = 8
    MAX_REQUEST_IDS = 256
    READY_SECONDS = 3.0
    CANCEL_SECONDS = .25
    STOP_SECONDS = .25
    OBSERVATION_SECONDS = .25

    def __init__(self, context, *, synthetic_mode=False, fault=SyntheticFault.NONE, operation=SyntheticOperation.HASH):
        if type(context) is not ProcessContext or synthetic_mode is not True or type(fault) is not SyntheticFault or type(operation) is not SyntheticOperation:
            raise ProcessWorkerDenied()
        self._owner = current_thread()
        self._lock = Lock()
        self._wake = Event()
        self._io_stop = Event()
        self._io_failure = Event()
        self._eof = Event()
        self._in = queue.Queue(maxsize=4)
        self._out = queue.Queue(maxsize=1)
        self._context = context
        self._instance = uuid.uuid4().hex
        self._fault = fault
        self._operation = operation
        self._max_payload = MAX_PAYLOAD if operation is SyntheticOperation.HASH else grounded_protocol.MAX_PAYLOAD
        self._thread = None
        self._process = None
        self._started = self._ready = self._closing = self._alive = False
        self._child_exit = self._cleanup = self._io_alive = self._forced = False
        self._pid = self._exit = self._error = None
        self._observed = 0.0
        self._sdk_free = False
        self._env_keys = ()
        self._job = None
        self._sequence = 0
        self._seen = set()
        self._results = deque()

    def _owner_only(self):
        if current_thread() is not self._owner: raise ProcessWorkerDenied()

    def start(self, *, user_confirmed=False):
        self._owner_only()
        with self._lock:
            if user_confirmed is not True or self._started or self._closing: raise ProcessWorkerDenied()
            self._started = True
            self._thread = Thread(target=self._run, name='LiveCueSyntheticProcess', daemon=True)
            try: self._thread.start()
            except Exception:
                self._closing = True
                self._error = 'process_start_failed'
                raise ProcessWorkerDenied() from None

    def read(self):
        # Cached native observations only. No Popen.poll/wait/pipe read here.
        with self._lock:
            fresh = self._observed > 0 and 0 <= time.monotonic()-self._observed <= self.OBSERVATION_SECONDS
            return ProcessWorkerView(self._started, self._ready and fresh and not self._closing,
                self._job is not None, self._closing, bool(self._thread and self._thread.is_alive()),
                self._alive, self._observed, fresh, self._pid, self._exit, self._child_exit,
                self._cleanup, self._io_alive, self._job.stage if self._job else None,
                self._error, self._forced, self._sdk_free, self._env_keys, len(self._results), self._operation.value)

    def submit(self, request_id, payload, *, expected, ttl_ms=1000, delay_ms=0, user_confirmed=False):
        self._owner_only()
        if (user_confirmed is not True or not identifier(request_id) or type(payload) is not bytes
                or len(payload) > self._max_payload or type(expected) is not ProcessContext
                or not integer(ttl_ms, 1, 3000) or not integer(delay_ms, 0, 1000)):
            raise ProcessWorkerDenied()
        with self._lock:
            if (not self._ready or self._closing or self._error or self._job is not None
                    or expected != self._context or time.monotonic()-self._observed > self.OBSERVATION_SECONDS
                    or len(self._results) >= self.MAX_RESULTS or len(self._seen) >= self.MAX_REQUEST_IDS
                    or request_id in self._seen or self._sequence >= 2**31-1):
                raise ProcessWorkerDenied()
            self._sequence += 1
            deadline_ns = time.monotonic_ns()+ttl_ms*1_000_000
            ticket = ProcessTicket(self._instance, self._sequence, expected, request_id, deadline_ns)
            self._seen.add(request_id)
            self._job = _Job(ticket, payload, deadline_ns, delay_ms)
            self._wake.set()
            return ticket

    def cancel(self, ticket, *, user_confirmed=False):
        self._owner_only()
        with self._lock:
            if user_confirmed is not True: raise ProcessWorkerDenied()
            if self._job is not None and ticket is self._job.ticket:
                self._job.reason = 'cancelled'
            else:
                for index, outcome in enumerate(self._results):
                    if ticket is outcome.ticket:
                        self._results[index] = ProcessOutcome(ticket, 'discarded', 'cancelled')
                        break
                else: raise ProcessWorkerDenied()
            self._wake.set()

    def advance(self, context, *, user_confirmed=False):
        self._owner_only()
        with self._lock:
            old = self._context
            if (user_confirmed is not True or type(context) is not ProcessContext
                    or context.session_id != old.session_id or context.config_revision < old.config_revision
                    or context.context_revision < old.context_revision
                    or (context != old and context.epoch <= old.epoch)):
                raise ProcessWorkerDenied()
            if context != old:
                self._context = context
                if self._job: self._job.reason = 'context_changed'
                self._fence_results('context_changed')
                self._wake.set()

    def close(self):
        self._owner_only()
        with self._lock:
            self._closing = True
            self._ready = False
            if self._job: self._job.reason = self._job.reason or 'cancelled'
            self._fence_results('cancelled')
            if not self._started: self._cleanup = True
            self._wake.set()

    def _fence_results(self, code):
        for index, outcome in enumerate(self._results):
            if outcome.status == 'completed' and (code == 'cancelled' or outcome.ticket.context != self._context):
                self._results[index] = ProcessOutcome(outcome.ticket, 'discarded', code)
            elif outcome.status == 'completed' and time.monotonic_ns() >= outcome.ticket.deadline_ns:
                self._results[index] = ProcessOutcome(outcome.ticket, 'discarded', 'expired')

    def drain_results(self):
        self._owner_only()
        with self._lock:
            self._fence_results('cancelled' if self._closing else 'context_changed')
            result = tuple(self._results)
            self._results.clear()
            return result

    def wait_stopped(self, timeout=3.0):
        if current_thread() in (self._owner, self._thread) or type(timeout) not in (int, float) or not 0 <= timeout <= 3:
            raise ProcessWorkerDenied()
        thread = self._thread
        if thread: thread.join(timeout)
        with self._lock:
            return self._cleanup and not (thread and thread.is_alive())

    def _message(self, kind, **values):
        return dict(v=1 if self._operation is SyntheticOperation.HASH else grounded_protocol.VERSION, type=kind, instance=self._instance, **values)

    def _send(self, message):
        try: self._out.put_nowait(message); return True
        except queue.Full: return False

    def _finish(self, status, code, digest=None, size=0, *, response=None):
        job = self._job
        if job:
            self._results.append(ProcessOutcome(job.ticket, status, code, digest, size, response))
            self._job = None

    def _receive(self, message):
        # Supervisor holds metadata lock; no blocking native calls here.
        if message['instance'] != self._instance: raise ProcessProtocolError()
        kind = message['type']
        if kind == 'hello':
            if (self._ready or self._sdk_free or message['pid'] != self._pid
                    or set(message['env_keys']) != {'PATH', 'SYSTEMROOT'}): raise ProcessProtocolError()
            self._sdk_free = message['sdk_free']
            self._env_keys = tuple(message['env_keys'])
            if not self._closing: self._ready = True
            return
        if not self._sdk_free: raise ProcessProtocolError()
        if kind == 'stopped':
            if not self._closing: raise ProcessProtocolError()
            return  # Acknowledgement is not exit evidence.
        job = self._job
        if kind not in ('started', 'result') or job is None: raise ProcessProtocolError()
        expected = dict(sequence=job.ticket.sequence, request_id=job.ticket.request_id, **job.ticket.context.fields())
        if any(message[k] != value for k, value in expected.items()): raise ProcessProtocolError()
        if kind == 'started':
            if job.stage != 'sent': raise ProcessProtocolError()
            job.stage = 'started'
        else:
            if job.stage != 'started': raise ProcessProtocolError()
            reason = job.reason
            if job.ticket.context != self._context: reason = 'context_changed'
            if time.monotonic_ns() >= job.deadline_ns: reason = reason or 'expired'
            if self._closing: reason = reason or 'cancelled'
            if reason: self._finish('discarded', reason)
            elif message['status'] == 'completed':
                if message['size'] != len(job.payload): raise ProcessProtocolError()
                if self._operation is SyntheticOperation.HASH:
                    self._finish('completed', 'synthetic_hash_completed', message['digest'], message['size'])
                else:
                    self._finish('completed', 'synthetic_grounded_response', message['digest'], message['size'],
                                 response=grounded_protocol.response_bytes(message['response']))
            else: self._finish('discarded', message['status'])

    def _run(self):
        process = None
        io_threads = []
        stop_at = None
        stop_sent = False
        eof_at = None
        start = time.monotonic()
        try:
            root = Path(__file__).resolve().parents[3]
            child = Path(__file__).with_name('synthetic_child.py')
            # Exact allowlist: never copy inherited credentials, proxy or Python env.
            executable = str(Path(sys._base_executable).resolve())
            environment = {'SystemRoot': os.environ.get('SystemRoot', r'C:\Windows'),
                           'PATH': str(Path(executable).parent)}
            command = [executable, '-I', '-B', '-S', '-X', 'utf8', str(child),
                       '--instance', self._instance, '--fault', self._fault.value]
            if self._operation is SyntheticOperation.GROUNDED: command += ['--operation', 'grounded']
            process = subprocess.Popen(command,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0, close_fds=True, shell=False, executable=executable, cwd=str(root), env=environment,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            self._process = process  # Retain owned handle if termination cannot be confirmed.
            def reader():
                try:
                    while not self._io_stop.is_set():
                        message = (read_frame if self._operation is SyntheticOperation.HASH else grounded_protocol.read_frame)(process.stdout.read)
                        self._in.put_nowait(message)
                        message = None
                        self._wake.set()
                except EOFError: self._eof.set(); self._wake.set()
                except Exception: self._io_failure.set(); self._wake.set()
            def writer():
                try:
                    while not self._io_stop.is_set():
                        try: message = self._out.get(timeout=.02)
                        except queue.Empty: continue
                        # Revalidate before the first native write. Pending jobs
                        # cancelled while queued must never reach the child.
                        with self._lock:
                            job = self._job
                            if message['type'] == 'job':
                                if job is None or message['sequence'] != job.ticket.sequence:
                                    message = None
                                    job = None
                                    continue
                                reason = job.reason
                                if self._closing: reason = reason or 'cancelled'
                                if job.ticket.context != self._context: reason = 'context_changed'
                                if time.monotonic_ns() >= job.deadline_ns: reason = reason or 'expired'
                                if reason:
                                    self._finish('discarded', reason)
                                    message = None
                                    job = None
                                    self._wake.set()
                                    continue
                                job.stage = 'sent'
                            elif message['type'] == 'cancel':
                                if job is None or message['sequence'] != job.ticket.sequence:
                                    message = None
                                    job = None
                                    continue
                        (write_frame if self._operation is SyntheticOperation.HASH else grounded_protocol.write_frame)(process.stdin.write, message)
                        message = None
                        job = None
                except Exception: self._io_failure.set(); self._wake.set()
            with self._lock:
                self._pid = process.pid
                self._io_alive = True
            for target, name in ((reader, 'Output'), (writer, 'Input')):
                thread = Thread(target=target, name='SyntheticProcess'+name, daemon=True)
                io_threads.append(thread)
                thread.start()
            while True:
                exit_code = process.poll()
                now = time.monotonic()
                with self._lock:
                    self._alive = exit_code is None
                    self._observed = now
                    self._exit = exit_code
                    # Drain final frames even if the child exited between observations.
                    for _ in range(4):
                        try: message = self._in.get_nowait()
                        except queue.Empty: break
                        self._receive(message)
                        message = None
                    if exit_code is not None:
                        self._child_exit = True
                        if not self._closing: self._error = 'child_exited_unexpectedly'
                        break
                    if self._io_failure.is_set(): raise ProcessProtocolError()
                    if self._eof.is_set() and not self._closing:
                        self._ready = False
                        self._error = 'child_pipe_closed'
                        if eof_at is None: eof_at = now
                        if now-eof_at >= .05: break
                    if not self._sdk_free and now-start >= self.READY_SECONDS:
                        self._error = 'child_ready_timeout'
                        break
                    job = self._job
                    if self._closing:
                        if stop_at is None: stop_at = now
                        if not stop_sent: stop_sent = self._send(self._message('stop'))
                        if now-stop_at >= self.STOP_SECONDS: break
                    elif job:
                        if time.monotonic_ns() >= job.deadline_ns: job.reason = job.reason or 'expired'
                        if job.reason:
                            if job.stage == 'queued': self._finish('discarded', job.reason)
                            else:
                                if job.cancel_at is None: job.cancel_at = now
                                if job.stage != 'enqueued' and not job.cancel_sent:
                                    job.cancel_sent = self._send(self._message('cancel', sequence=job.ticket.sequence))
                                if now-job.cancel_at >= self.CANCEL_SECONDS:
                                    self._error = 'child_cancel_timeout'
                                    break
                        elif job.stage == 'queued':
                            message = self._message('job', sequence=job.ticket.sequence,
                                request_id=job.ticket.request_id, **job.ticket.context.fields(),
                                payload=base64.b64encode(job.payload).decode('ascii'),
                                deadline_ns=job.deadline_ns, delay_ms=job.delay_ms)
                            if self._send(message): job.stage = 'enqueued'
                            message = None
                self._wake.wait(.01)
                self._wake.clear()
        except ProcessProtocolError:
            with self._lock: self._error = 'child_protocol_rejected'
        except Exception:
            with self._lock: self._error = 'process_worker_failed'
        finally:
            with self._lock:
                self._ready = False
                self._closing = True
                if self._job:
                    reason = self._job.reason
                    self._finish('discarded' if reason else 'failed', reason or self._error or 'child_stopped')
            if process is not None:
                try:
                    if process.poll() is None:
                        with self._lock: self._forced = True
                        process.terminate()  # Owned Popen/native handle, never kill by stale PID.
                    process.wait(timeout=.5)
                except Exception:
                    try:
                        process.kill()
                        process.wait(timeout=.5)
                    except Exception: pass
                with self._lock:
                    self._exit = process.poll()
                    self._child_exit = self._exit is not None
                    self._alive = not self._child_exit
                    self._observed = time.monotonic()
                self._io_stop.set()
                for thread in io_threads:
                    if thread.ident is not None: thread.join(.5)
                io_alive = any(t.is_alive() for t in io_threads)
                if self._child_exit and not io_alive:
                    for stream in (process.stdin, process.stdout):
                        if stream is not None: stream.close()
                    self._process = None
                with self._lock:
                    self._io_alive = io_alive
                    self._cleanup = self._child_exit and not io_alive and process.stdin.closed and process.stdout.closed
                    if not self._cleanup: self._error = 'child_cleanup_unconfirmed'
            else:
                with self._lock: self._cleanup = True
            # Remove input bodies/messages after stopping; metadata results stay bounded.
            for pending in (self._in, self._out):
                while True:
                    try: pending.get_nowait()
                    except queue.Empty: break
