"""Default API window. Construction never reads credentials or opens a socket.

Q48: one QApplication can run more than one session. A confirmed stop offers `새 세션` in the
window; that closes the window through the normal path, `app.exec()` returns because the last
window is gone, and this module composes a fresh controller/window for the same application.
Closing the window any other way ends the app exactly as before.
"""
MODES=('presentation','interview')


def carry_usage(access,usage):
    """Keep one GroqUsage object per app run: the day counters and the day rule never reset."""
    if usage is None:return
    from backend.livecue.application.groq_usage import GroqUsage
    if not isinstance(usage,GroqUsage) or access.usage is usage:return
    # No groq_session change: the session and both providers share the same counter object.
    access.usage=usage;access.stt.usage=usage;access.llm.usage=usage


def restore_mode(window,mode):
    """Carry the last presentation/interview choice into the new window (before any start)."""
    if mode not in MODES:return
    index=window.generation_mode.findData(mode)
    if index>=0 and window.generation_mode.currentIndex()!=index:window.generation_mode.setCurrentIndex(index)


class GroqSessions:
    """Repeated Groq sessions in one QApplication.

    The window owns the stop/close/cleanup path and stays alive until `settle()`; the teardown
    keeps the original order (event loop returned, then key/session close, worker join, delete).
    """
    def __init__(self,app,*,external_enabled=True,source_factory=None,compose=None):
        self.app=app;self.external_enabled=external_enabled;self.source_factory=source_factory
        self._compose=compose
        self.controller=None;self.access=None;self.window=None
        self.usage=None;self.mode=None;self.clean=True
    def open(self):
        from .groq_window import GroqWindow
        controller,access=self.build()
        carry_usage(access,self.usage)
        self.usage=access.usage
        controller.start()
        kwargs={} if self.source_factory is None else {'dictation_source_factory':self.source_factory}
        window=GroqWindow(controller,access,**kwargs)
        restore_mode(window,self.mode)
        self.controller,self.access,self.window=controller,access,window
        window.show()
        return window
    def build(self):
        from .provider_composition import compose
        composer=compose if self._compose is None else self._compose
        return composer(external_enabled=self.external_enabled)
    def settle(self):
        """After the event loop returned: clean the closed window; reopen only if it asked to."""
        window=self.window
        if window is None or window.isVisible():return False
        self.window=None
        restart=bool(getattr(window,'restart_requested',False))
        mode=getattr(window,'restart_mode',None)
        if mode in MODES:self.mode=mode
        self.clean=self.finalize(window)
        if not restart or not self.clean:return False
        self.open()
        return True
    def finalize(self,window):
        from concurrent.futures import ThreadPoolExecutor
        from PySide6.QtCore import QCoreApplication,QEvent
        clean=True
        try:
            if self.access is not None:self.access.close()
            def finish():
                if not self.controller.wait_stopped(5):return False
                if not window._safe_to_close(self.controller.read()):return False
                # Editor workers discard queues, but their session libraries also need clearing.
                service=self.controller._generation.service
                service._presentation.close();service._interview.close()
                return True
            with ThreadPoolExecutor(1) as pool:clean=bool(pool.submit(finish).result(6))
        except Exception:clean=False
        window._timer.stop();window._focus_reveal_timer.stop();window.deleteLater()
        QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
        return clean


def run_groq(*,offscreen_smoke=False):
    import os
    if offscreen_smoke:
        import sys
        os.environ['QT_QPA_PLATFORM']='offscreen'
        def guard(event,args):
            if event in ('socket.__new__','socket.connect','socket.bind','subprocess.Popen','os.system'):
                raise RuntimeError('offline_groq_forbidden_io')
        sys.addaudithook(guard)
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QTimer
    app=QApplication.instance() or QApplication([])
    sessions=GroqSessions(app,external_enabled=True)
    window=sessions.open()
    if offscreen_smoke:QTimer.singleShot(100,window.close)
    # One event loop per session; it returns once the last window is closed.
    code=app.exec()
    while sessions.settle():code=app.exec()
    return code if sessions.clean else 1
