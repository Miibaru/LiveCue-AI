"""Explicit inert mobile composition. No listeners, FastAPI, sockets or startup."""
from .engine_session import EngineSession,SessionControl
from .android_audio_source import AndroidAudioSource
from .local_stt_workflow import LocalSTTWorkflow


class AndroidSTTWorkflow(LocalSTTWorkflow):
    _ORIGIN='android_stt';_ORIGIN_ATTR='_android_speech'

    def __init__(self,*args,source,**kwargs):
        super().__init__(*args,**kwargs);self._source=source

    def consume(self,*args,**kwargs):
        try:return super().consume(*args,**kwargs)
        finally:
            # A confirmed transcript changes context/epoch. Flush pending audio
            # before returning the receipt, without waiting for another frame.
            self._source.status()


class MobileLink:
    def __init__(self,session,*,enabled=False,user_confirmed=False,session_audio_fence=False):
        if enabled is not True or user_confirmed is not True:raise ValueError('mobile_link_explicit_opt_in_required')
        if type(session) is not EngineSession:raise ValueError('session_required')
        self._session=session;self._closed=False;self._bridge=None
        self.source=AndroidAudioSource(lambda:self._session.snapshot(),session_audio_fence=session_audio_fence)

    @property
    def session(self):return self._session

    def _ready(self):
        if self._closed:raise ValueError('mobile_link_closed')

    def apply_control(self,action,*,expected,settings=None):
        """Mobile worker control entry point, not a remote authorization gate.

        Fence audio BEFORE attempting a control, including rejected/stale ones.
        RESUME never restarts the source or grants capture permission.
        """
        self._ready()
        if action is not SessionControl.RESUME:self.source.stop()
        return self.session.apply_control(action,expected=expected,settings=settings)

    def pause(self):
        return self.apply_control(SessionControl.PAUSE,expected=self.session.snapshot())

    def stop(self):
        return self.apply_control(SessionControl.STOP,expected=self.session.snapshot())

    def update_context(self,*,expected_revision):
        self._ready();self.source.stop()
        return self.session.update_context(expected_revision=expected_revision)

    def replace_session(self,session):
        self._ready()
        if type(session) is not EngineSession or session is self.session:raise ValueError('new_session_required')
        self.source.stop();self.session.stop()
        if self._bridge is not None:self._bridge.close();self._bridge=None
        self._session=session

    def stt_workflow(self,materials,provider):
        self._ready()
        if materials._session is not self.session:raise ValueError('mobile_session_mismatch')
        if self._bridge is not None:raise ValueError('mobile_workflow_already_bound')
        self._bridge=AndroidSTTWorkflow(materials,provider,local_confirmed=True,source=self.source)
        return self._bridge

    def close(self):
        self.source.stop()
        if self._bridge is not None:self._bridge.close();self._bridge=None
        self._closed=True
