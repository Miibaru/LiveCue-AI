"""Worker-only PDF raw-bytes importer, always through the fixed owned child.

No caller-constructed extraction object, unrestricted pypdf import or path API.
The native host's fixed workspace paths remain a development composition.
"""
import asyncio
import hashlib
from threading import Event, current_thread, main_thread
from .pdf_contract import PdfDenied, PdfFailure, decode_pdf_reply, MAX_INPUT
from ..providers.contracts import Cancellation


def parse_pdf(value, cancellation):
    if current_thread() is main_thread(): raise PdfDenied('pdf_resource_limit')
    try: asyncio.get_running_loop()
    except RuntimeError: pass
    else: raise PdfDenied('pdf_resource_limit')
    if (type(value) is not bytes or not 1 <= len(value) <= MAX_INPUT
            or type(cancellation) is not Cancellation or cancellation.cancelled):
        raise PdfDenied()
    class CancelEvent(Event):
        def is_set(self): return super().is_set() or cancellation.cancelled
    # Package import, with no global sys.path mutation and no parent pypdf.
    from scripts.pdf_native_port import run_pdf
    result = run_pdf(value, user_confirmed=True, cancel=CancelEvent(), timeout=10)
    if result.status != 'completed' or not result.audit.get('cleanup_verified') or cancellation.cancelled:
        raise PdfDenied('pdf_resource_limit')
    parsed = decode_pdf_reply(result.response, expected_sha256=hashlib.sha256(value).hexdigest())
    if type(parsed) is PdfFailure: raise PdfDenied(parsed.code)
    return parsed
