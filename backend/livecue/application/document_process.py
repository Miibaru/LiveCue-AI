"""Worker-only document bytes port with final session and one-shot consume fences.

No parser, filesystem, subprocess or GUI is built in. Trusted composition supplies
the bounded owned-process port. A successful port reply is staged privately;
actual document/schema validation and material registration remain separate.
"""
import asyncio
from dataclasses import dataclass, field
import math
from threading import Event, RLock, current_thread, main_thread
import time
from typing import Protocol

from .engine_session import EngineSession, Snapshot
from ..providers.contracts import Cancellation

MAX_INPUT = 20*1024*1024
MAX_REPLY = 3*1024*1024


class DocumentProcessDenied(ValueError):
    def __init__(self):
        super().__init__('document_process_unavailable')


@dataclass(frozen=True)
class DocumentByteReply:
    status: str
    data: bytes | None = field(default=None, repr=False)
    cleanup_verified: bool = False


class DocumentBytePort(Protocol):
    def run(self, value: bytes, *, cancellation: Event, timeout: float) -> DocumentByteReply: ...


@dataclass(frozen=True)
class DocumentProcessTicket:
    status: str


class _SessionFence(Event):
    def __init__(self, session, expected, cancellation, deadline):
        super().__init__()
        self.session, self.expected = session, expected
        self.cancellation, self.deadline = cancellation, deadline

    def is_set(self):
        return (super().is_set() or self.cancellation.cancelled
            or time.monotonic() >= self.deadline or self.session.snapshot() != self.expected)


class SessionDocumentProcess:
    """One active or staged request, no queue/retry; paused local editing allowed.

    Lock order is session -> bridge when both are needed. Never hold either lock
    during native IO, validation, thread joins, or private payload parsing.
    """
    def __init__(self, session, port):
        if type(session) is not EngineSession or not callable(getattr(port, 'run', None)):
            raise DocumentProcessDenied()
        self._session, self._port = session, port
        self._lock = RLock()
        self._inflight = self._pending = None
        self._closed = False

    @staticmethod
    def _background():
        if current_thread() is main_thread():
            raise DocumentProcessDenied()
        try: asyncio.get_running_loop()
        except RuntimeError: return
        raise DocumentProcessDenied()

    def run(self, value, *, expected, cancellation, user_confirmed=False, timeout=10):
        self._background()
        if (user_confirmed is not True or type(value) is not bytes or not 1 <= len(value) <= MAX_INPUT
                or type(expected) is not Snapshot or type(cancellation) is not Cancellation
                or type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 10):
            raise DocumentProcessDenied()
        fence = _SessionFence(self._session, expected, cancellation, time.monotonic()+timeout)
        def admit():
            with self._lock:
                if self._pending is not None and self._pending[4].is_set():
                    self._pending = None
                if self._closed or self._inflight is not None or self._pending is not None or fence.is_set():
                    raise DocumentProcessDenied()
                self._inflight = fence
        if not self._session.commit_local_if_current(expected, cancellation, admit):
            return DocumentProcessTicket('discarded')
        try:
            reply = self._port.run(value, cancellation=fence, timeout=timeout)
            if (type(reply) is not DocumentByteReply or reply.status != 'completed'
                    or reply.cleanup_verified is not True or type(reply.data) is not bytes
                    or not 1 <= len(reply.data) <= MAX_REPLY):
                return DocumentProcessTicket('discarded' if fence.is_set() else 'failed')
            ticket = DocumentProcessTicket('ready')
            def retain():
                with self._lock:
                    if self._closed or self._inflight is not fence or self._pending is not None or fence.is_set():
                        raise DocumentProcessDenied()
                    self._pending = (ticket, reply.data, expected, cancellation, fence)
            if not self._session.commit_local_if_current(expected, cancellation, retain):
                return DocumentProcessTicket('discarded')
            return ticket
        except Exception:
            return DocumentProcessTicket('discarded' if fence.is_set() else 'failed')
        finally:
            with self._lock:
                if self._inflight is fence:
                    self._inflight = None

    def consume(self, ticket, *, user_confirmed=False):
        """Return private immutable bytes once, at a current-session linearization.

        The downstream parser/result validator must run outside the session lock
        and use a fresh final registration fence. This grants no data selection.
        """
        self._background()
        if user_confirmed is not True:
            raise DocumentProcessDenied()
        with self._lock:
            pending = self._pending
            if self._closed or pending is None or pending[0] is not ticket:
                raise DocumentProcessDenied()
        _, value, expected, cancellation, fence = pending
        selected = []
        def accept():
            with self._lock:
                if self._closed or self._pending is not pending or fence.is_set():
                    raise DocumentProcessDenied()
                self._pending = None
                selected.append(value)
        try:
            if not self._session.commit_local_if_current(expected, cancellation, accept):
                raise DocumentProcessDenied()
            return selected[0]
        finally:
            # Invalidated tickets do not retain private bytes waiting for reuse.
            with self._lock:
                if self._pending is pending:
                    self._pending = None
                    fence.set()

    def discard(self, ticket, *, user_confirmed=False):
        self._background()
        with self._lock:
            if user_confirmed is not True or self._pending is None or self._pending[0] is not ticket:
                raise DocumentProcessDenied()
            self._pending[4].set()
            self._pending = None

    def close(self):
        """Nonblocking local cancellation; caller still owns native completion."""
        with self._lock:
            self._closed = True
            if self._inflight is not None: self._inflight.set()
            if self._pending is not None: self._pending[4].set()
            self._pending = None
