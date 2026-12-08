"""Bounded, fail-closed replacement of a caller-owned staged regular file.

No rewrite/delete fallback and no repeated upstream operation. Callers retain
single-writer ownership, content validation, durable reservation and path-root
checks. These checks are not an OS sandbox against malicious directory changes.
A stalled filesystem syscall still requires an owning process deadline.
"""
from dataclasses import dataclass
import math
from pathlib import Path
import stat
import time

DELAYS = (.01, .02, .04, .08, .10)
MAX_SECONDS = .5
RETRY_WINERRORS = frozenset((5, 32))


class ReplaceUnavailable(OSError):
    def __init__(self, code, winerror=None):
        self.code = code
        self.winerror = winerror
        super().__init__('bounded_replace_' + code)


@dataclass(frozen=True)
class ReplaceReport:
    attempts: int
    wait_seconds: float


def _signature(path, *, absent=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if absent:return None
        raise ReplaceUnavailable('source_unavailable') from None
    except OSError as exc:
        raise ReplaceUnavailable('path_unavailable', getattr(exc,'winerror',None)) from None
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info,'st_file_attributes',0) & 0x400):
        raise ReplaceUnavailable('regular_unlinked_file_required')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def replace_bounded(source, target, *, cancelled=lambda:False, deadline=None,
                    clock=time.monotonic, sleep=time.sleep):
    """At most six replace calls, five waits totalling 250ms and a 500ms budget.

    Retry only Windows 5/32, and only while both original file identities/content
    metadata remain unchanged. A shorter caller deadline wins. The staged file
    and old target remain on terminal failure for the caller's audit; no retry
    starts a new network request, parse or accounting reservation.
    """
    if (not isinstance(source,Path) or not isinstance(target,Path)
            or not callable(cancelled) or not callable(clock) or not callable(sleep)):
        raise ReplaceUnavailable('invalid_arguments')
    source, target = source.absolute(), target.absolute()
    if source == target or source.parent != target.parent or '..' in source.parts + target.parts:
        raise ReplaceUnavailable('same_directory_required')
    now = clock()
    if (type(now) not in (int,float) or not math.isfinite(now)
            or deadline is not None and (type(deadline) not in (int,float) or not math.isfinite(deadline))):
        raise ReplaceUnavailable('invalid_deadline')
    end = min(now + MAX_SECONDS, deadline) if deadline is not None else now + MAX_SECONDS
    original_source = _signature(source)
    original_target = _signature(target,absent=True)
    waited = 0.0
    last_error = None
    for attempt in range(1,len(DELAYS)+2):
        is_cancelled = cancelled()
        if type(is_cancelled) is not bool:raise ReplaceUnavailable('invalid_cancellation')
        if is_cancelled:raise ReplaceUnavailable('cancelled',last_error)
        current = clock()
        if current < now or current >= end:raise ReplaceUnavailable('expired',last_error)
        if _signature(source) != original_source:raise ReplaceUnavailable('source_changed',last_error)
        if _signature(target,absent=True) != original_target:raise ReplaceUnavailable('target_changed',last_error)
        try:
            source.replace(target)
            return ReplaceReport(attempt,round(waited,6))
        except OSError as exc:
            last_error = getattr(exc,'winerror',None)
            if last_error not in RETRY_WINERRORS:
                raise ReplaceUnavailable('io_error',last_error) from None
            if attempt > len(DELAYS):raise ReplaceUnavailable('retry_limit',last_error) from None
        delay = DELAYS[attempt-1]
        current = clock()
        if current < now or current + delay >= end:raise ReplaceUnavailable('expired',last_error)
        sleep(delay)
        waited += delay
    raise AssertionError('Unreachable bounded replacement')
