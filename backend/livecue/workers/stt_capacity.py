"""One non-queued STT native call, shared across canonical tool import names."""
from threading import Event, Lock
STT_EXECUTION_SLOT = Lock()
STT_CLEANUP_REQUIRED = Event()
