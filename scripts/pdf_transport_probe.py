"""Native one-child PDF transport readiness probe; NOT a PDF parser adapter.

The source-pinned Android runner is untouched. Resource limits are attached to
the suspended direct interpreter before resume. Only synthetic input is currently
authorized. A later application adapter must add its final session/revision fence.
"""
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

if __package__:
    from .pdf_byte_frame import MAX_INPUT, MAX_OUTPUT, PdfFrameError, decode_single, write_frame
    from .pdf_resource_job import WindowsPdfJob
    from .windows_owned_job import Capture, OwnedJobError
else:
    from pdf_byte_frame import MAX_INPUT, MAX_OUTPUT, PdfFrameError, decode_single, write_frame
    from pdf_resource_job import WindowsPdfJob
    from windows_owned_job import Capture, OwnedJobError
from backend.livecue.workers.pdf_capacity import PDF_EXECUTION_SLOT

ROOT = Path(__file__).resolve().parents[1]
_SINGLE = PDF_EXECUTION_SLOT
_MODES = ('runtime', 'stall', 'no_read', 'flood', 'malformed', 'trailing', 'failed')


def _scratch_root():
    work = (ROOT/'.work').resolve()
    if not work.is_relative_to(ROOT.resolve()) or work == ROOT.resolve():
        raise OwnedJobError('isolated_workspace_required')
    return work


@dataclass(frozen=True)
class PdfTransportReceipt:
    status: str
    response: bytes | None = field(default=None, repr=False)
    audit: dict = field(default_factory=dict, repr=False)


def run_probe(payload, *, user_confirmed=False, mode='runtime', timeout=10, cancel=None):
    """Worker-only explicit synthetic opt-in, bytes-only, one non-queued child.

    Response is retained only on clean exit, valid single frame, current deadline
    and non-cancelled token AFTER complete native/IO cleanup. No payload/output/
    stderr/exception text (or content hash) is included in the audit.
    """
    if (user_confirmed is not True or type(payload) is not bytes or not 1 <= len(payload) <= MAX_INPUT
            or type(mode) is not str or mode not in _MODES
            or type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 10
            or (cancel is not None and not isinstance(cancel, threading.Event))):
        raise OwnedJobError('pdf_probe_admission_denied')
    if cancel is not None and cancel.is_set():
        return PdfTransportReceipt('cancelled')
    if not _SINGLE.acquire(blocking=False):
        return PdfTransportReceipt('busy')
    try:
        with tempfile.TemporaryDirectory(prefix='pdf-byte-probe-', dir=_scratch_root()) as folder:
            return _run(payload, mode, timeout, cancel, Path(folder))
    finally:
        _SINGLE.release()


def _run(payload, mode, timeout, cancel, folder, *, parser=False, validate_reply=None):
    start = time.monotonic()
    row = dict(reason='setup_failed', job_assigned=False, gate_released=False,
        cleanup_verified=False, job_closed=False, process_handle_closed=False,
        host_sha256=hashlib.sha256((ROOT/'scripts'/('pdf_parser_child.py' if parser else 'pdf_transport_probe_child.py')).read_bytes()).hexdigest(),
        protocol_sha256=hashlib.sha256((ROOT/'scripts/pdf_byte_frame.py').read_bytes()).hexdigest())
    python = Path(sys._base_executable).resolve()
    row['runtime'] = 'direct_base_cpython_I_S_explicit_app_site_after_gate'
    process = job = writer = None
    captures = []
    overflow = threading.Event()
    write_failed = threading.Event()
    response = None
    try:
        job = WindowsPdfJob()
        row['native_limits'] = job.resource_limits()
        # Use one direct native interpreter, loading the approved app package
        # only after GO, without executing site/.pth startup hooks.
        env = dict(SystemRoot=os.environ.get('SystemRoot', r'C:\Windows'), TMP=str(folder), TEMP=str(folder))
        child = ROOT/'scripts'/('pdf_parser_child.py' if parser else 'pdf_transport_probe_child.py')
        process = subprocess.Popen([str(python), '-I', '-S', '-B', '-u', str(child), mode],
            executable=str(python), cwd=folder, env=env, shell=False, close_fds=True,
            creationflags=subprocess.CREATE_NO_WINDOW|0x4, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        row['identity'] = job.attach(process)
        row['job_assigned'] = True
        if Path(row['identity']['process_image']).resolve() != python:
            raise OwnedJobError('direct_interpreter_image_mismatch')
        row['pre_resume_accounting'] = job.accounting()
        for pipe, cap in ((process.stdout, MAX_OUTPUT+8), (process.stderr, 4096)):
            c = Capture(pipe, cap, overflow)
            captures.append(c)
            c.thread.start()
        if (cancel is not None and cancel.is_set()) or time.monotonic()-start >= timeout:
            row['reason'] = 'cancelled' if cancel is not None and cancel.is_set() else 'deadline'
        else:
            row['primary_resume'] = job.resume_primary(process)
            def send():
                try:
                    process.stdin.write(b'GO\n')
                    row['gate_released'] = True
                    write_frame(process.stdin.write, payload, limit=MAX_INPUT)
                    process.stdin.flush()
                except (OSError, ValueError):
                    write_failed.set()
                finally:
                    try: process.stdin.close()
                    except OSError: write_failed.set()
            writer = threading.Thread(target=send, name='pdf-owned-byte-input', daemon=True)
            writer.start()
            while True:
                if cancel is not None and cancel.is_set():
                    row['reason'] = 'cancelled'; break
                if time.monotonic()-start >= timeout:
                    row['reason'] = 'deadline'; break
                if overflow.is_set():
                    row['reason'] = 'output_limit'; break
                if process.poll() is not None:
                    row['reason'] = 'completed' if process.returncode == 0 else 'host_failed'
                    break
                time.sleep(.005)
    except Exception as exc:
        row['error_type'] = type(exc).__name__
    finally:
        errors = []
        # Kill before joining the writer: a child can deliberately stop reading.
        if process is not None:
            try:
                if job is not None and job.accounting()['active']: job.terminate()
                if process.poll() is None: process.terminate()
                row['host_exit'] = process.wait(timeout=3)
            except Exception as exc: errors.append('root:'+type(exc).__name__)
        if writer is not None:
            writer.join(timeout=2)
            if writer.is_alive(): errors.append('input_thread_still_alive')
        if process is not None and (writer is None or not writer.is_alive()):
            try: process.stdin.close()
            except OSError: pass
        for capture in captures:
            capture.thread.join(timeout=2)
            if capture.thread.is_alive(): errors.append('capture_thread_still_alive')
            else: capture.pipe.close()
        if job is not None:
            try:
                end = time.monotonic()+3
                while job.accounting()['active'] and time.monotonic() < end: time.sleep(.005)
                row['final_accounting'] = job.accounting()
            except Exception as exc: errors.append('accounting:'+type(exc).__name__)
            try: job.close(); row['job_closed'] = True
            except Exception as exc: errors.append('job_close:'+type(exc).__name__)
        if process is not None and process.returncode is not None:
            process._handle.Close()
            row['process_handle_closed'] = True
        row['cleanup_errors'] = errors
        row['cleanup_verified'] = (not errors and row['job_closed'] and row['process_handle_closed']
            and row.get('final_accounting', {}).get('active') == 0)
        row['input_thread_stopped'] = writer is None or not writer.is_alive()
        row['capture_threads_stopped'] = all(not c.thread.is_alive() for c in captures)
        row['output_captured_bytes'] = len(captures[0].data) if captures else 0
        row['stderr_captured_bytes'] = len(captures[1].data) if len(captures)>1 else 0
    if overflow.is_set(): row['reason'] = 'output_limit'
    if row['reason'] == 'completed':
        if not row['cleanup_verified'] or write_failed.is_set(): row['reason'] = 'cleanup_or_input_failed'
        elif captures[1].data: row['reason'] = 'host_failed'
        else:
            try:
                response = decode_single(bytes(captures[0].data), limit=MAX_OUTPUT)
                if parser:
                    if validate_reply is None: raise PdfFrameError()
                    validate_reply(response)
                else:
                    message = json.loads(response)
                    expected = dict(mode='synthetic-bytes-only', package='pypdf', version='6.21.1',
                        size=len(payload), digest=hashlib.sha256(payload).hexdigest(), isolated=1, no_site=1)
                    if message != expected: raise PdfFrameError()
            except (ValueError, UnicodeError):
                row['reason'] = 'invalid_response'; response = None
    if cancel is not None and cancel.is_set(): row['reason'] = 'cancelled'
    elif row['reason'] == 'completed' and time.monotonic()-start >= timeout: row['reason'] = 'deadline'
    if row['reason'] != 'completed': response = None
    # Drop private buffers; receipts carry no failed response or stderr text.
    for capture in captures:
        if not capture.thread.is_alive(): capture.data.clear()
    row['seconds'] = round(time.monotonic()-start, 4)
    return PdfTransportReceipt(row['reason'], response, row)
