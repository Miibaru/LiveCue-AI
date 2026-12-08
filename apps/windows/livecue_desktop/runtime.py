"""Trusted synthetic demo composition. No registration is decoded from CLI data."""
from backend.livecue.application.runtime_catalog import RuntimeCatalog,RuntimeMode,RuntimeSelection,RuntimeSpec
from backend.livecue.domain.engines import EngineSettings

class DemoRuntime:
    def __init__(self,stt=None,llm=None,*,synthetic_confirmed=False):
        if synthetic_confirmed is not True:raise ValueError('Explicit synthetic composition required')
        self.catalog=RuntimeCatalog();self._controller=None;self.registrations={}
        self.stt=stt;self.llm=llm;settings=EngineSettings();enabled=set()
        for kind,provider in (('stt',stt),('llm',llm)):
            if provider is None:continue
            enabled.add(kind)
            self.registrations[kind]=self.catalog.register_simulation(RuntimeSpec(kind,RuntimeMode.SIMULATION,getattr(settings,kind)),
                provider,synthetic_confirmed=True,close_signal=lambda kind=kind:self._signal_close(kind))
        self.composition=self.catalog.compose('synthetic-desktop-demo',settings,
            RuntimeSelection(RuntimeMode.SIMULATION,RuntimeMode.SIMULATION),enabled=frozenset(enabled))
        self.initial_paused=self.session.snapshot().paused
        self.provenance=tuple(self.composition.provenance(k) if k in enabled else None for k in ('stt','llm'))
    @property
    def session(self):return self.composition.session
    def attach_controller(self,controller):
        if self._controller is not None or controller._status._session is not self.session:raise ValueError('Wrong demo controller')
        self._controller=controller
    def _signal_close(self,kind):
        # Worker APIs are signal-only. Never call owner-bound provider.close here.
        controller=self._controller
        if controller is None:return # No worker or provider could have been started.
        worker=controller._stt_demo if kind=='stt' else controller._generation
        if worker is not None:worker.cancel(close=True)
