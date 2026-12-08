"""PDF revision/physical-page provenance from the fixed owned bytes parser."""
from dataclasses import dataclass
from .materials import MaterialDenied, TextFormat
from ..providers.contracts import Cancellation
from ..ingestion.pdf_contract import PdfText, PdfDenied, PARSER


@dataclass(frozen=True)
class PdfLocation:
    document_id: str
    revision: int
    input_sha256: str
    content_sha256: str
    parser_version: str
    page_number: int
    start: int
    end: int
    page_start: int
    page_end: int


def import_pdf(library, document_id, value, cancellation, *, expected_revision=None, title=None):
    from ..ingestion.pdf import parse_pdf
    library._id(document_id); library._title(title)
    if (type(cancellation) is not Cancellation or cancellation.cancelled
            or expected_revision is not None and (type(expected_revision) is not int or expected_revision < 1)):
        raise MaterialDenied('invalid_pdf_import')
    with library._lock:
        library._active(); old=library._documents.get(document_id)
        if (old is None and expected_revision is not None
                or old is not None and old.revision != expected_revision):
            raise MaterialDenied('material_revision_conflict')
    try: parsed=parse_pdf(value,cancellation)
    except PdfDenied as error:
        raise MaterialDenied('material_import_cancelled' if cancellation.cancelled else error.code) from None
    if type(parsed) is not PdfText or parsed.parser_version != PARSER:
        raise MaterialDenied('invalid_pdf_origin')
    return library._commit(document_id,TextFormat.PDF,parsed.text,parsed.content_sha256,
        parsed.input_sha256,expected_revision,pdf_origin=parsed,cancellation=cancellation,title=title)


def locate_pdf(library, citation):
    with library._lock:
        library.validate_citation(citation)
        source=library.get(citation.document_id); origin=source.pdf_origin
        if (source.format is not TextFormat.PDF or type(origin) is not PdfText
                or origin.parser_version != source.parser_version or origin.input_sha256 != source.input_sha256
                or origin.content_sha256 != source.content_sha256 or origin.text != source.text):
            raise MaterialDenied('pdf_origin_required')
        return tuple(PdfLocation(source.document_id,source.revision,source.input_sha256,
            source.content_sha256,source.parser_version,page.number,max(citation.start,page.start),
            min(citation.end,page.end),max(citation.start,page.start)-page.start,
            min(citation.end,page.end)-page.start)
            for page in origin.pages if max(citation.start,page.start)<min(citation.end,page.end))


def validate_pdf_locations(library,citation,locations):
    if type(locations) is not tuple:
        raise MaterialDenied('invalid_pdf_locations')
    integers=('revision','page_number','start','end','page_start','page_end')
    strings=('document_id','input_sha256','content_sha256','parser_version')
    if any(type(p) is not PdfLocation or any(type(getattr(p,k)) is not int for k in integers)
            or any(type(getattr(p,k)) is not str for k in strings) for p in locations):
        raise MaterialDenied('invalid_pdf_locations')
    if locations != locate_pdf(library,citation):
        raise MaterialDenied('pdf_location_mismatch')
    return True
