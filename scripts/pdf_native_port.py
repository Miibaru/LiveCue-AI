"""Explicit local PDF bytes execution port for current-session worker composition.

No file picker, storage, microphone, cloud, automatic document input, or retry.
Only synthetic documents are authorized for development tests in this phase.
"""
import hashlib
import math
import tempfile
import threading
from backend.livecue.application.document_process import DocumentByteReply
from backend.livecue.ingestion.pdf_contract import MAX_INPUT, PdfFailure, decode_pdf_reply
if __package__:
    from .pdf_transport_probe import ROOT, _SINGLE, _run, _scratch_root, PdfTransportReceipt
    from .windows_owned_job import OwnedJobError
else:
    from pdf_transport_probe import ROOT, _SINGLE, _run, _scratch_root, PdfTransportReceipt
    from windows_owned_job import OwnedJobError


def run_pdf(value, *, user_confirmed=False, timeout=10, cancel=None):
    if (user_confirmed is not True or type(value) is not bytes or not 1 <= len(value) <= MAX_INPUT
            or type(timeout) not in (int,float) or not math.isfinite(timeout) or not 0 < timeout <= 10
            or cancel is not None and not isinstance(cancel, threading.Event)):
        raise OwnedJobError('pdf_native_admission_denied')
    if cancel is not None and cancel.is_set(): return PdfTransportReceipt('cancelled')
    if not _SINGLE.acquire(blocking=False): return PdfTransportReceipt('busy')
    try:
        digest = hashlib.sha256(value).hexdigest()
        outcome = {}
        def validate(raw):
            parsed = decode_pdf_reply(raw, expected_sha256=digest)
            outcome['document_status'] = 'error' if type(parsed) is PdfFailure else 'ok'
            if type(parsed) is PdfFailure: outcome['document_error_code'] = parsed.code
        from pathlib import Path
        with tempfile.TemporaryDirectory(prefix='pdf-parser-', dir=_scratch_root()) as folder:
            result = _run(value, 'parse', timeout, cancel, Path(folder), parser=True, validate_reply=validate)
        if result.status == 'completed': result.audit.update(outcome)
        result.audit['core_sha256'] = hashlib.sha256((ROOT/'backend/livecue/ingestion/pdf_core.py').read_bytes()).hexdigest()
        result.audit['schema_sha256'] = hashlib.sha256((ROOT/'backend/livecue/ingestion/pdf_contract.py').read_bytes()).hexdigest()
        return result
    finally: _SINGLE.release()


class PdfNativePort:
    def run(self, value, *, cancellation, timeout):
        result = run_pdf(value, user_confirmed=True, cancel=cancellation, timeout=timeout)
        return DocumentByteReply(result.status, result.response, result.audit.get('cleanup_verified',False))
