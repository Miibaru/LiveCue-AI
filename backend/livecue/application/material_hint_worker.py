"""One owned worker, one replaceable pending selection; terms stay in memory only."""
import threading

from .term_hint import extract_terms


class MaterialHintWorker:
    def __init__(self, load, current_selection, *, extractor=extract_terms):
        self._load=load;self._current_selection=current_selection;self._extract=extractor
        self._lock=threading.Lock();self._wake=threading.Event();self._thread=None
        self._closed=False;self._generation=0;self._requested=None;self._pending=None
        self._result=(None,None)

    def get(self, selection):
        """Never wait for extraction. Return a result only for this exact selection."""
        with self._lock:
            if self._closed:return None
            if self._requested!=selection:
                self._generation+=1;self._requested=selection
                self._result=(None,None)
                self._pending=(selection,self._generation) if selection else None
                self._wake.set()
                if selection and self._thread is None:
                    self._thread=threading.Thread(target=self._run,name='LiveCueMaterialHint',daemon=True)
                    self._thread.start()
            return self._result[1] if self._result[0]==selection else None

    def _cancelled(self, selection, generation):
        with self._lock:
            return (self._closed or generation!=self._generation
                    or selection!=self._current_selection())

    def _run(self):
        while True:
            self._wake.wait()
            with self._lock:
                if self._closed:return
                pending=self._pending;self._pending=None;self._wake.clear()
            if pending is None:continue
            selection,generation=pending
            observed_cancel=False
            def cancelled():
                nonlocal observed_cancel
                observed_cancel=observed_cancel or self._cancelled(selection,generation)
                return observed_cancel
            try:
                texts=self._load(selection)
                hint=None if cancelled() else self._extract(texts,cancelled=cancelled)
            except Exception:
                hint=None
            with self._lock:
                current=self._current_selection()
                if (not self._closed and generation==self._generation
                        and not observed_cancel and selection==current):
                    self._result=(selection,hint)
                elif not self._closed and generation==self._generation and self._pending is None:
                    # A cancelled A->B->A job must not leave A permanently
                    # requested without a result. Only a later get resubmits.
                    self._requested=None
            texts=None;hint=None

    def invalidate(self):
        """Explicit UI confirmation may retry once; polling never calls this."""
        with self._lock:
            if self._closed:return
            self._generation+=1;self._requested=None;self._pending=None;self._result=(None,None)

    def close(self):
        """Signal from UI without joining it; shutdown joins from the runtime worker."""
        with self._lock:
            self._closed=True;self._generation+=1;self._pending=None
            self._result=(None,None);self._requested=None;self._wake.set()

    def wait_closed(self, timeout=5):
        with self._lock:
            thread=self._thread
            started=thread is not None and thread.ident is not None
        if started:thread.join(timeout)
        return thread is None or not thread.is_alive()
