"""In-memory simulation only. No socket, SDK, model, file or microphone access."""

from dataclasses import replace

from ..domain.engines import LLMEngine, STTEngine
from .contracts import LLMReply, ProviderInfo, STTCapabilities, STTReply, TranscriptEvent


class PendingFake:
    """Admission is immediate; response consumption may cooperate with cancellation."""
    def __init__(self, finish):
        self._finish = finish

    def finish(self):
        return self._finish()


class FakeSTTProvider:
    simulated = True

    def __init__(self, engine, *, text='합성 시험 발화입니다.', before_return=None, fail=False):
        if type(engine) is not STTEngine:
            raise ValueError('Expected STT engine')
        self.engine = engine
        self.capabilities = STTCapabilities(partial_transcripts=engine is STTEngine.GEMINI_LIVE)
        self.text = text
        self.before_return = before_return
        self.fail = fail
        self.calls = 0

    def transcribe(self, settings, identity, segment, cancellation):
        return self.begin_transcribe(settings, identity, segment, cancellation).finish()

    def begin_transcribe(self, settings, identity, segment, cancellation):
        if cancellation.cancelled:
            raise RuntimeError('Cancelled before synthetic admission')
        self.calls += 1
        return PendingFake(lambda: self._finish(settings, segment, cancellation))

    def _finish(self, settings, segment, cancellation):
        if self.before_return:
            self.before_return(cancellation)
        if self.fail:
            raise RuntimeError('Synthetic provider failure')
        if cancellation.cancelled:
            raise RuntimeError('Cancelled synthetic work')
        event = TranscriptEvent(segment.segment_id, 1, self.text)
        events = (replace(event, is_final=False), replace(event, revision=2)) if self.capabilities.partial_transcripts else (event,)
        return STTReply(ProviderInfo(settings.provider, settings.model, settings.revision, settings.device), events)


class FakeLLMProvider:
    simulated = True

    def __init__(self, engine, *, raw_json='{"synthetic":true}', before_return=None, fail=False):
        if type(engine) is not LLMEngine:
            raise ValueError('Expected LLM engine')
        self.engine = engine
        self.raw_json = raw_json
        self.before_return = before_return
        self.fail = fail
        self.calls = 0

    def generate(self, settings, identity, payload, cancellation):
        return self.begin_generate(settings, identity, payload, cancellation).finish()

    def begin_generate(self, settings, identity, payload, cancellation):
        if cancellation.cancelled:
            raise RuntimeError('Cancelled before synthetic admission')
        self.calls += 1
        return PendingFake(lambda: self._finish(settings, cancellation))

    def _finish(self, settings, cancellation):
        if self.before_return:
            self.before_return(cancellation)
        if self.fail:
            raise RuntimeError('Synthetic provider failure')
        if cancellation.cancelled:
            raise RuntimeError('Cancelled synthetic work')
        return LLMReply(ProviderInfo(settings.provider, settings.model, settings.revision, settings.device), self.raw_json)
