"""Bounded GUI admission/cache; execute only on the existing desktop worker."""
from collections import deque
from dataclasses import dataclass, field
import os
from pathlib import Path, PureWindowsPath
import stat
from threading import Lock, current_thread
import time

from .material_editor import (MaterialEditor, MaterialEditCommand, MaterialEditAction, MaterialEditDenied,
    validate_material_command,PptxMaterialCommand,PptxMaterialAction)
from .engine_session import Snapshot
from ..domain.engines import identifier
from ..domain.materials import MaterialLibrary, TextFormat
from ..providers.contracts import Cancellation
from .material_reference import MaterialReferenceQuery,MaterialReferencePreview,validate_reference_query
from ..ingestion.pdf_contract import ERRORS as PDF_ERRORS


@dataclass(frozen=True)
class MaterialFileImport:
    document_id: str
    path: str = field(repr=False)
    title: str = field(repr=False)
    expected_revision: int | None = None


@dataclass(frozen=True)
class PptxFileImport:
    asset_id:str
    path:str=field(repr=False)
    title:str=field(repr=False)
    streams:tuple=()
    expected_import_revision:int|None=None


@dataclass(frozen=True)
class MaterialEditTicket:
    sequence: int


@dataclass(frozen=True)
class MaterialEditOutcome:
    ticket: MaterialEditTicket
    status: str
    code: str


@dataclass(frozen=True)
class MaterialReferencePublication:
    ticket:MaterialEditTicket
    expected:Snapshot=field(repr=False)
    preview:MaterialReferencePreview=field(repr=False)


@dataclass(frozen=True)
class _Request:
    ticket: MaterialEditTicket
    command: object = field(repr=False)
    expected: Snapshot = field(repr=False)
    cancellation: Cancellation = field(repr=False)


def validate_import(command):
    if (type(command) not in (MaterialFileImport,PptxFileImport) or type(command.path) is not str or
            not 1 <= len(command.path) <= 32767):
        raise MaterialEditDenied()
    if type(command) is PptxFileImport:
        validate_material_command(PptxMaterialCommand(PptxMaterialAction.IMPORT,command.asset_id,
            b'placeholder',command.streams,command.expected_import_revision,command.title))
        suffixes=('.pptx',)
    else:
        validate_material_command(MaterialEditCommand(MaterialEditAction.PUT, command.document_id,
            command.expected_revision, TextFormat.DIRECT, 'placeholder', command.title))
        suffixes=('.txt','.md','.docx','.pdf')
    path = PureWindowsPath(command.path)
    if (not path.is_absolute() or len(path.drive) != 2 or path.drive[1] != ':' or
            path.suffix.lower() not in suffixes or
            any(':' in part for part in path.parts[1:]) or
            '\x00' in command.path or '..' in path.parts):
        raise MaterialEditDenied()


def load_import(command, cancellation):
    """Local regular non-reparse files; same bounded reader for PPTX assets.

    Local provisioning/file selection is trusted. Reparse checks are not an
    atomic defense against a malicious process replacing parent directories.
    """
    validate_import(command)
    if os.name != 'nt' or os.path.isreserved(command.path) or cancellation.cancelled:
        raise MaterialEditDenied()
    path = Path(command.path)
    for candidate in (path, *path.parents):
        info = candidate.lstat()
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise MaterialEditDenied()
    if not stat.S_ISREG(path.stat().st_mode):
        raise MaterialEditDenied()
    chunks = []
    total = 0
    with path.open('rb') as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > MaterialLibrary.MAX_INPUT_BYTES:
            raise MaterialEditDenied()
        while True:
            if cancellation.cancelled:
                raise MaterialEditDenied()
            data = source.read(min(65536, MaterialLibrary.MAX_INPUT_BYTES-total+1))
            if not data:
                break
            chunks.append(data); total += len(data)
            if total > MaterialLibrary.MAX_INPUT_BYTES:
                raise MaterialEditDenied()
        after = os.fstat(source.fileno())
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise MaterialEditDenied()
    if cancellation.cancelled:
        raise MaterialEditDenied()
    if type(command) is PptxFileImport:
        return PptxMaterialCommand(PptxMaterialAction.IMPORT,command.asset_id,b''.join(chunks),
            command.streams,command.expected_import_revision,command.title)
    return MaterialEditCommand(MaterialEditAction.PUT, command.document_id, command.expected_revision,
        {'.txt':TextFormat.TXT,'.md':TextFormat.MD,'.docx':TextFormat.DOCX,'.pdf':TextFormat.PDF}[path.suffix.lower()],
        b''.join(chunks), command.title)


class MaterialEditChannel:
    MAX_PENDING = 2
    MAX_RECORDS = 8

    def __init__(self, editor):
        if type(editor) is not MaterialEditor:
            raise MaterialEditDenied()
        self.editor = editor
        self._ui = current_thread()
        self._worker = None
        self._lock = Lock()
        self._pending = deque(); self._results = deque()
        self._active = None; self._catalog = None
        self._reference=None
        self._sequence = 0; self._closed = False

    @property
    def busy(self):
        with self._lock:return bool(self._pending or self._active is not None)

    def post(self, command, expected):
        if current_thread() is not self._ui or type(expected) is not Snapshot:
            raise MaterialEditDenied()
        if type(command) is MaterialReferenceQuery:
            validate_reference_query(command)
        elif type(command) in (MaterialFileImport,PptxFileImport):
            validate_import(command)
        else:
            validate_material_command(command)
        with self._lock:
            if (self._closed or self._catalog is None or self._catalog.expected != expected or
                    len(self._pending) >= self.MAX_PENDING or
                    len(self._pending)+len(self._results)+(self._active is not None) >= self.MAX_RECORDS or
                    self._sequence >= 2**63-1):
                raise MaterialEditDenied()
            self._sequence += 1
            self._reference=None
            ticket = MaterialEditTicket(self._sequence)
            pdf=(type(command) is MaterialFileImport and PureWindowsPath(command.path).suffix.lower()=='.pdf'
                or type(command) is MaterialEditCommand and command.format is TextFormat.PDF)
            self._pending.append(_Request(ticket,command,expected,
                Cancellation(time.monotonic()+(10 if pdf else 3),time.monotonic)))
            return ticket

    def read(self, expected):
        with self._lock:
            if (self._closed or self._pending or self._active is not None or
                    self._catalog is None or self._catalog.expected != expected):
                return None
            return self._catalog

    def cancel(self, *, close=False):
        with self._lock:
            self._reference=None
            while self._pending:
                request = self._pending.popleft(); request.cancellation.cancel()
                self._results.append(MaterialEditOutcome(request.ticket,'discarded','material_edit_cancelled'))
            if self._active is not None:
                self._active.cancellation.cancel()
            if close:
                self._closed = True; self._catalog = None

    def cancel_reference(self):
        with self._lock:
            self._reference=None;remaining=deque()
            while self._pending:
                request=self._pending.popleft()
                if type(request.command) is MaterialReferenceQuery:
                    request.cancellation.cancel();self._results.append(MaterialEditOutcome(request.ticket,'discarded','reference_preview_cancelled'))
                else:remaining.append(request)
            self._pending=remaining
            if self._active is not None and type(self._active.command) is MaterialReferenceQuery:
                self._active.cancellation.cancel()

    def read_reference(self,expected):
        with self._lock:
            value=self._reference
            return value if (not self._closed and not self._pending and self._active is None and
                value is not None and value.expected==expected) else None

    def drain_results(self):
        if current_thread() is not self._ui:
            raise MaterialEditDenied()
        with self._lock:
            values=tuple(self._results);self._results.clear();return values

    def _worker_only(self):
        worker=current_thread()
        if worker is self._ui or self._worker is not None and self._worker is not worker:
            raise MaterialEditDenied()
        self._worker=worker

    def execute_next(self):
        self._worker_only()
        with self._lock:
            if self._closed or not self._pending:return
            request=self._pending.popleft();self._active=request
        outcome=MaterialEditOutcome(request.ticket,'error','material_edit_failed')
        try:
            command=request.command
            if request.cancellation.cancelled:raise MaterialEditDenied()
            if type(command) in (MaterialFileImport,PptxFileImport):
                if self.editor.snapshot().expected!=request.expected:raise MaterialEditDenied()
                command=load_import(command,request.cancellation)
            if type(command) is MaterialReferenceQuery:
                preview=self.editor.lookup_reference(command,request.expected,request.cancellation,user_confirmed=True)
                with self._lock:
                    if self._closed or request.cancellation.cancelled:raise MaterialEditDenied()
                    self._reference=MaterialReferencePublication(request.ticket,request.expected,preview)
                outcome=MaterialEditOutcome(request.ticket,'completed','reference_preview_ready')
            else:
                self.editor.apply(command,request.expected,request.cancellation,user_confirmed=True)
                outcome=MaterialEditOutcome(request.ticket,'completed','material_edit_applied')
        except MaterialEditDenied as error:
            code=error.code if error.code in PDF_ERRORS else 'material_edit_rejected_or_cancelled'
            outcome=MaterialEditOutcome(request.ticket,'rejected',code)
        except Exception:
            outcome=MaterialEditOutcome(request.ticket,'rejected','material_edit_rejected_or_cancelled')
        finally:
            with self._lock:
                self._results.append(outcome);self._active=None

    def publish(self):
        self._worker_only()
        with self._lock:
            if self._closed:return
        catalog=self.editor.snapshot()
        with self._lock:
            if not self._closed:self._catalog=catalog
