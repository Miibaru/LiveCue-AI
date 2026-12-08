"""One non-queued PDF execution slot shared by package and tool entry points."""
from threading import Lock

PDF_EXECUTION_SLOT = Lock()
