"""Transactional memory material editing for a future bounded desktop worker.

No filesystem, Qt, network or provider calls. Parse on an isolated library, then
commit with workflow -> session lock order and a final cancellation/CAS fence.
The caller must never run apply() or snapshot() on the UI thread.
"""
from dataclasses import dataclass, field
from enum import StrEnum
import time

from .engine_session import Snapshot
from .material_presentation import MaterialPresentation
from .material_search import MaterialSearch
from ..domain.engines import identifier
from ..domain.materials import MaterialLibrary, MaterialSnapshot, TextFormat, MaterialDenied
from ..ingestion.pdf_contract import ERRORS as PDF_ERRORS
from ..providers.contracts import Cancellation


class MaterialEditDenied(ValueError):
    def __init__(self,code='material_edit_unavailable'):
        self.code=code if type(code) is str and code in PDF_ERRORS else 'material_edit_unavailable'
        super().__init__(self.code)


class MaterialEditAction(StrEnum):
    PUT = 'put'
    DELETE = 'delete'
    SELECT = 'select'


@dataclass(frozen=True)
class MaterialEditCommand:
    action: MaterialEditAction
    document_id: str | None = None
    expected_revision: int | None = None
    format: TextFormat | None = None
    value: str | bytes | None = field(default=None, repr=False)
    title: str | None = field(default=None, repr=False)
    selection: tuple = ()


class PptxMaterialAction(StrEnum):
    IMPORT='pptx.import'
    DELETE='pptx.delete'


@dataclass(frozen=True)
class PptxMaterialCommand:
    action:PptxMaterialAction
    asset_id:str
    value:bytes|None=field(default=None,repr=False)
    streams:tuple=()
    expected_import_revision:int|None=None
    title:str|None=field(default=None,repr=False)


@dataclass(frozen=True)
class MaterialEditorItem:
    source: MaterialSnapshot = field(repr=False)
    title: str = field(repr=False)
    selected: bool


@dataclass(frozen=True)
class MaterialEditorSnapshot:
    expected: Snapshot
    items: tuple[MaterialEditorItem, ...] = field(repr=False)
    selection: tuple
    version: int
    pptx_assets: tuple = field(default=(),repr=False)


def validate_material_command(command):
    """Cheap bounded admission only: no parsing, hashing, encoding or backend."""
    if type(command) is PptxMaterialCommand:
        from ..domain.pptx_materials import asset_identifier,validate_streams
        try:
            asset_identifier(command.asset_id)
            if type(command.action) is not PptxMaterialAction:raise MaterialEditDenied()
            rev=command.expected_import_revision
            if rev is not None and (type(rev) is not int or rev<1):raise MaterialEditDenied()
            if command.action is PptxMaterialAction.IMPORT:
                validate_streams(command.streams);MaterialLibrary._title(command.title)
                if (type(command.value) is not bytes or len(command.value)>MaterialLibrary.MAX_INPUT_BYTES
                        or command.title is None):raise MaterialEditDenied()
            elif (rev is None or command.value is not None or command.streams!=()
                    or type(command.streams) is not tuple or command.title is not None):raise MaterialEditDenied()
        except Exception:raise MaterialEditDenied() from None
        return
    if type(command) is not MaterialEditCommand or type(command.action) is not MaterialEditAction:
        raise MaterialEditDenied()
    if command.action is MaterialEditAction.SELECT:
        if (command.document_id is not None or command.expected_revision is not None or
                command.format is not None or command.value is not None or command.title is not None or
                type(command.selection) is not tuple or len(command.selection) > MaterialLibrary.MAX_DOCUMENTS):
            raise MaterialEditDenied()
        seen = set()
        for item in command.selection:
            if (type(item) is not tuple or len(item) != 2 or not identifier(item[0], 64) or
                    type(item[1]) is not int or item[1] < 1 or item[0] in seen):
                raise MaterialEditDenied()
            seen.add(item[0])
        return
    if not identifier(command.document_id, 64) or command.selection != () or type(command.selection) is not tuple:
        raise MaterialEditDenied()
    if command.expected_revision is not None and (
            type(command.expected_revision) is not int or command.expected_revision < 1):
        raise MaterialEditDenied()
    if command.action is MaterialEditAction.DELETE:
        if (command.expected_revision is None or command.format is not None or
                command.value is not None or command.title is not None):
            raise MaterialEditDenied()
        return
    if (type(command.format) is not TextFormat or type(command.title) is not str or
            not 1 <= len(command.title) <= 120 or not command.title.strip() or
            any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in command.title)):
        raise MaterialEditDenied()
    if command.format is TextFormat.PPTX:raise MaterialEditDenied()
    if command.format is TextFormat.DIRECT:
        if type(command.value) is not str or len(command.value) > MaterialLibrary.MAX_CHARACTERS:
            raise MaterialEditDenied()
    elif type(command.value) is not bytes or len(command.value) > MaterialLibrary.MAX_INPUT_BYTES:
        raise MaterialEditDenied()


class MaterialEditor:
    def __init__(self, workflow):
        if type(workflow) is not MaterialPresentation:
            raise MaterialEditDenied()
        self._workflow = workflow
        self._session = workflow._session
        self._titles = {}
        self._version = 0

    def _ready(self, expected, cancellation):
        if (type(expected) is not Snapshot or type(cancellation) is not Cancellation or
                cancellation.cancelled or expected.closed):
            raise MaterialEditDenied()
        self._workflow._ready()
        if self._session.snapshot() != expected:
            raise MaterialEditDenied()

    def snapshot(self):
        """Worker-only immutable publication; no IO and no live backend handles."""
        flow = self._workflow
        try:
            with flow._lock:
                with self._session._lock:
                    flow._ready()
                    state = self._session.snapshot()
                    with flow._library._lock:
                        flow._library._active()
                        sources = tuple(flow._library._documents.values())
                        selection = flow._selection
                        items = tuple(MaterialEditorItem(source,
                            source.title or self._titles.get(source.document_id, source.document_id),
                            (source.document_id, source.revision) in selection) for source in sources)
                        return MaterialEditorSnapshot(state, items, selection, self._version,
                            tuple(flow._library._pptx_assets.values()))
        except Exception:
            raise MaterialEditDenied() from None

    def apply(self, command, expected, cancellation, *, user_confirmed=False):
        if user_confirmed is not True:
            raise MaterialEditDenied()
        validate_material_command(command)
        flow = self._workflow
        staged = None
        committed = False
        try:
            # Capture a consistent baseline. Existing workflow mutations increase
            # the session context revision, including those outside this editor.
            with flow._lock:
                with self._session._lock:
                    self._ready(expected, cancellation)
                    original = flow._library
                    old_selection = flow._selection
                    old_version = self._version
                    staged = original.fork_in_memory()
                    titles = self._titles.copy()

            if type(command) is PptxMaterialCommand:
                if command.action is PptxMaterialAction.IMPORT:
                    staged.put_pptx(command.asset_id,command.value,cancellation,streams=command.streams,
                        expected_import_revision=command.expected_import_revision,title=command.title)
                else:staged.delete_pptx(command.asset_id,expected_import_revision=command.expected_import_revision)
            elif command.action is MaterialEditAction.PUT:
                if command.format is TextFormat.DOCX:
                    staged.put_docx(command.document_id,command.value,cancellation,
                        expected_revision=command.expected_revision,title=command.title)
                elif command.format is TextFormat.PDF:
                    deadline=time.monotonic()+10
                    def clock():
                        return deadline if cancellation.cancelled or self._session.snapshot()!=expected else time.monotonic()
                    linked=Cancellation(deadline,clock)
                    staged.put_pdf(command.document_id,command.value,linked,
                        expected_revision=command.expected_revision,title=command.title)
                else:
                    staged.put(command.document_id, command.format, command.value,
                               expected_revision=command.expected_revision,title=command.title)
                titles[command.document_id] = command.title
            elif command.action is MaterialEditAction.DELETE:
                staged.delete(command.document_id, expected_revision=command.expected_revision)
                titles.pop(command.document_id, None)

            if command.action is MaterialEditAction.SELECT:
                if command.selection:
                    staged.select(command.selection)
                selection = command.selection
            else:
                # Editing/deleting a selected revision removes that old selection.
                # It does not silently authorize the newly edited source.
                selection = tuple((doc, revision) for doc, revision in old_selection
                    if doc in staged._documents and staged._documents[doc].revision == revision)

            search = MaterialSearch(staged)
            with flow._lock:
                with self._session._lock:
                    self._ready(expected, cancellation)
                    if (flow._library is not original or flow._selection != old_selection or
                            self._version != old_version):
                        raise MaterialEditDenied()
                    if command.action is MaterialEditAction.SELECT and selection == old_selection:
                        return self.snapshot()
                    # Final bounded swap, with no file/model/UI callback under locks.
                    flow._library = staged
                    flow._search = search
                    flow._selection = selection
                    titles = {doc:title for doc,title in titles.items() if doc in staged._documents}
                    self._titles = titles
                    self._version += 1
                    committed = True
                    flow._touch()
                    return self.snapshot()
        except MaterialDenied as error:
            if type(command) is MaterialEditCommand and command.format is TextFormat.PDF:
                raise MaterialEditDenied(error.code) from None
            raise MaterialEditDenied() from None
        except Exception:
            raise MaterialEditDenied() from None
        finally:
            # A successful swap leaves old immutable snapshots to existing owners.
            # Logical reference release is not physical text erasure.
            if staged is not None and not committed:
                staged.close()

    def lookup_reference(self,query,expected,cancellation,*,user_confirmed=False):
        if user_confirmed is not True:raise MaterialEditDenied()
        from .material_reference import lookup_reference
        try:return lookup_reference(self,query,expected,cancellation)
        except Exception:raise MaterialEditDenied() from None
