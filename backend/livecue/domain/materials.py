"""Bounded, memory-only TXT/MD/direct text with exact Unicode citation spans.

No filesystem, Markdown renderer, network or generation calls. Call on a worker;
the caller owns file selection, bounded transport and external-transmission consent.
"""

from bisect import bisect_right
from dataclasses import dataclass, field
from enum import StrEnum
import hashlib
from threading import RLock

from .engines import identifier


class MaterialDenied(Exception):
    def __init__(self, code):
        self.code=code
        super().__init__(code)


class TextFormat(StrEnum):
    DIRECT='direct'
    TXT='txt'
    MD='md'
    DOCX='docx'
    PPTX='pptx'
    PDF='pdf'


@dataclass(frozen=True)
class MaterialSnapshot:
    document_id: str
    revision: int
    format: TextFormat
    content_sha256: str
    input_sha256: str
    text: str = field(repr=False)
    line_starts: tuple[int, ...] = field(repr=False)
    parser_version: str = 'plain-text-v1'
    docx_origin: object = field(default=None, repr=False)
    title: str|None = field(default=None, repr=False)
    pptx_origin: object = field(default=None, repr=False)
    pdf_origin: object = field(default=None, repr=False)


@dataclass(frozen=True)
class DocxLocation:
    document_id: str
    revision: int
    input_sha256: str
    content_sha256: str
    parser_version: str
    word_namespace: str
    part: str
    element_path: str
    start: int
    end: int
    paragraph_start: int
    paragraph_end: int


@dataclass(frozen=True)
class MaterialCitation:
    document_id: str
    revision: int
    content_sha256: str
    start: int
    end: int
    line_start: int
    line_end: int
    quote: str = field(repr=False)
    offset_unit: str = 'unicode_codepoint'


def _line_starts(text):
    # CRLF is one break; standalone CR/LF are also breaks. Never normalize text.
    starts=[0];i=0
    while i<len(text):
        if text[i]=='\r':
            i+=2 if text[i:i+2]=='\r\n' else 1
            starts.append(i)
        elif text[i]=='\n':
            i+=1;starts.append(i)
        else:i+=1
    return tuple(starts)


class MaterialLibrary:
    MAX_INPUT_BYTES=20*1024*1024
    MAX_CHARACTERS=1_000_000
    MAX_TOTAL_CHARACTERS=4_000_000
    MAX_DOCUMENTS=64
    MAX_QUOTE_CHARACTERS=400

    def __init__(self):
        self._documents={};self._pptx_assets={};self._revision=0;self._characters=0
        self._lock=RLock();self._closed=False

    def _active(self):
        if self._closed:raise MaterialDenied('materials_closed')

    @staticmethod
    def _id(document_id):
        if not identifier(document_id,64):raise MaterialDenied('invalid_document_id')

    @staticmethod
    def _title(title):
        if title is not None and (type(title) is not str or not 1<=len(title)<=120 or not title.strip()
                or any(ord(c)<32 or ord(c)==127 or 0xD800<=ord(c)<=0xDFFF for c in title)):
            raise MaterialDenied('invalid_material_title')

    def _parse(self,format,value):
        if type(format) is not TextFormat:raise MaterialDenied('unsupported_text_format')
        if format is TextFormat.DOCX:raise MaterialDenied('docx_requires_cancellable_import')
        if format is TextFormat.PPTX:raise MaterialDenied('pptx_requires_asset_import')
        if format is TextFormat.PDF:raise MaterialDenied('pdf_requires_owned_import')
        if format is TextFormat.DIRECT:
            if type(value) is not str:raise MaterialDenied('direct_text_required')
            if len(value)>self.MAX_CHARACTERS:raise MaterialDenied('material_too_large')
            text=value
            try:raw=text.encode('utf-8',errors='strict')
            except UnicodeError:raise MaterialDenied('invalid_unicode') from None
        else:
            if type(value) is not bytes:raise MaterialDenied('utf8_bytes_required')
            if len(value)>self.MAX_INPUT_BYTES:raise MaterialDenied('material_too_large')
            raw=value
            try:text=raw.decode('utf-8-sig',errors='strict')
            except UnicodeError:raise MaterialDenied('utf8_required') from None
        if len(raw)>self.MAX_INPUT_BYTES or len(text)>self.MAX_CHARACTERS:
            raise MaterialDenied('material_too_large')
        if not text.strip():raise MaterialDenied('empty_material')
        if '\x00' in text:raise MaterialDenied('binary_text_rejected')
        return text,hashlib.sha256(text.encode('utf-8')).hexdigest(),hashlib.sha256(raw).hexdigest()

    def put(self,document_id,format,value,*,expected_revision=None,title=None):
        """Create with None or replace by exact revision. Never reads a path.

        A library-wide increasing revision prevents delete/recreate ABA. Parse
        first, then compare and commit under one lock; failed imports change none.
        """
        self._id(document_id)
        self._title(title)
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision<1):
            raise MaterialDenied('invalid_expected_revision')
        text,content_hash,input_hash=self._parse(format,value)
        return self._commit(document_id,format,text,content_hash,input_hash,expected_revision,title=title)

    def put_docx(self,document_id,value,cancellation,*,expected_revision=None,title=None):
        """Worker-only bytes import; parse before the revision/cancellation fence.

        Do not accept caller-constructed extraction results as trusted origin.
        No filesystem, editor/UI admission or presentation-context mutation.
        """
        from ..ingestion.docx import parse_docx
        self._id(document_id)
        self._title(title)
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision<1):
            raise MaterialDenied('invalid_expected_revision')
        origin=parse_docx(value,cancellation)
        if not origin.text.strip():raise MaterialDenied('empty_material')
        if '\x00' in origin.text:raise MaterialDenied('binary_text_rejected')
        return self._commit(document_id,TextFormat.DOCX,origin.text,origin.content_sha256,
            origin.input_sha256,expected_revision,origin=origin,cancellation=cancellation,title=title)

    def _commit(self,document_id,format,text,content_hash,input_hash,expected_revision,*,origin=None,pdf_origin=None,cancellation=None,title=None):
        starts=_line_starts(text)
        with self._lock:
            self._active();old=self._documents.get(document_id)
            if old is not None and old.format is TextFormat.PDF and origin is None and pdf_origin is None:
                raise MaterialDenied('pdf_requires_owned_import')
            if old is not None and old.format is TextFormat.PPTX:raise MaterialDenied('pptx_requires_asset_edit')
            if any(document_id==asset+'.'+stream for asset in self._pptx_assets for stream in ('slide','notes')):
                raise MaterialDenied('pptx_requires_asset_edit')
            if cancellation is not None and cancellation.cancelled:raise MaterialDenied('material_import_cancelled')
            if (old is None and expected_revision is not None
                    or old is not None and expected_revision!=old.revision):
                raise MaterialDenied('material_revision_conflict')
            if old is None and len(self._documents)>=self.MAX_DOCUMENTS:
                raise MaterialDenied('material_count_limit')
            size=self._characters-(len(old.text) if old else 0)+len(text)
            if size>self.MAX_TOTAL_CHARACTERS:raise MaterialDenied('material_total_limit')
            revision=self._revision+1
            parsed=origin if origin is not None else pdf_origin
            snapshot=MaterialSnapshot(document_id,revision,format,content_hash,input_hash,text,starts,
                parsed.parser_version if parsed is not None else 'plain-text-v1',origin,title,pdf_origin=pdf_origin)
            self._documents[document_id]=snapshot;self._characters=size;self._revision=revision
            return snapshot

    def get(self,document_id):
        self._id(document_id)
        with self._lock:
            self._active()
            if document_id not in self._documents:raise MaterialDenied('material_not_found')
            return self._documents[document_id]

    def delete(self,document_id,*,expected_revision):
        self._id(document_id)
        if type(expected_revision) is not int or expected_revision<1:raise MaterialDenied('invalid_expected_revision')
        with self._lock:
            old=self.get(document_id)
            if old.format is TextFormat.PPTX:raise MaterialDenied('pptx_requires_asset_edit')
            if expected_revision!=old.revision:raise MaterialDenied('material_revision_conflict')
            del self._documents[document_id];self._characters-=len(old.text);self._revision+=1

    def select(self,revisions):
        """Consistent current snapshot of an explicit bounded trusted selection."""
        if type(revisions) is not tuple or not 1<=len(revisions)<=self.MAX_DOCUMENTS:
            raise MaterialDenied('invalid_material_selection')
        seen=set()
        with self._lock:
            self._active();result=[]
            for item in revisions:
                if type(item) is not tuple or len(item)!=2:raise MaterialDenied('invalid_material_selection')
                document_id,revision=item
                self._id(document_id)
                if document_id in seen or type(revision) is not int or revision<1:
                    raise MaterialDenied('invalid_material_selection')
                seen.add(document_id);source=self.get(document_id)
                if revision!=source.revision:raise MaterialDenied('stale_material')
                result.append(source)
            return tuple(result)

    def cite(self,document_id,revision,start,end):
        with self._lock:
            source=self.get(document_id)
            if type(revision) is not int or revision!=source.revision:raise MaterialDenied('stale_material')
            if (type(start) is not int or type(end) is not int or not 0<=start<end<=len(source.text)
                    or end-start>self.MAX_QUOTE_CHARACTERS):raise MaterialDenied('invalid_material_span')
            quote=source.text[start:end]
            if not quote.strip():raise MaterialDenied('empty_material_quote')
            return MaterialCitation(document_id,revision,source.content_sha256,start,end,
                bisect_right(source.line_starts,start),bisect_right(source.line_starts,end-1),quote)

    def validate_citation(self,citation):
        # Recompute from current trusted text; every locator/hash/quote must match.
        if type(citation) is not MaterialCitation:raise MaterialDenied('invalid_material_citation')
        if (type(citation.line_start) is not int or type(citation.line_end) is not int
                or type(citation.content_sha256) is not str or type(citation.quote) is not str
                or type(citation.offset_unit) is not str):
            raise MaterialDenied('invalid_material_citation')
        with self._lock:
            expected=self.cite(citation.document_id,citation.revision,citation.start,citation.end)
            if citation!=expected:raise MaterialDenied('material_citation_mismatch')
            return True

    def fork_in_memory(self):
        """Isolated mutable index sharing only immutable snapshots; no IO."""
        with self._lock:
            self._active();result=MaterialLibrary()
            result._documents=self._documents.copy()
            result._pptx_assets=self._pptx_assets.copy()
            result._revision=self._revision;result._characters=self._characters
            return result

    def locate_docx(self,citation):
        """Resolve a current citation to original XML paragraphs, never pages.

        Separator newlines are extraction boundaries, not XML paragraph text.
        Locations use global codepoint offsets plus offsets within each block.
        """
        with self._lock:
            self.validate_citation(citation)
            source=self.get(citation.document_id);origin=source.docx_origin
            if source.format is not TextFormat.DOCX or origin is None:
                raise MaterialDenied('docx_origin_required')
            return tuple(DocxLocation(source.document_id,source.revision,source.input_sha256,
                source.content_sha256,source.parser_version,origin.word_namespace,block.part,
                block.element_path,max(citation.start,block.start),min(citation.end,block.end),
                max(citation.start,block.start)-block.start,min(citation.end,block.end)-block.start)
                for block in origin.blocks if max(citation.start,block.start)<min(citation.end,block.end))

    def put_pptx(self,asset_id,value,cancellation,*,streams,expected_import_revision=None,title=None):
        from .pptx_materials import import_pptx
        return import_pptx(self,asset_id,value,cancellation,streams=streams,
            expected_import_revision=expected_import_revision,title=title)

    def put_pdf(self,document_id,value,cancellation,*,expected_revision=None,title=None):
        from .pdf_materials import import_pdf
        return import_pdf(self,document_id,value,cancellation,expected_revision=expected_revision,title=title)

    def locate_pdf(self,citation):
        from .pdf_materials import locate_pdf
        return locate_pdf(self,citation)

    def validate_pdf_locations(self,citation,locations):
        from .pdf_materials import validate_pdf_locations
        return validate_pdf_locations(self,citation,locations)

    def get_pptx_asset(self,asset_id):
        from .pptx_materials import asset_identifier
        asset_identifier(asset_id)
        with self._lock:
            self._active()
            if asset_id not in self._pptx_assets:raise MaterialDenied('pptx_asset_not_found')
            return self._pptx_assets[asset_id]

    def delete_pptx(self,asset_id,*,expected_import_revision):
        from .pptx_materials import delete_pptx
        return delete_pptx(self,asset_id,expected_import_revision=expected_import_revision)

    def locate_pptx(self,citation):
        from .pptx_materials import locate_pptx
        return locate_pptx(self,citation)

    def close(self):
        # Drops library references only; no claim to erase caller snapshots/strings.
        with self._lock:
            self._documents.clear();self._pptx_assets.clear();self._characters=0;self._closed=True
