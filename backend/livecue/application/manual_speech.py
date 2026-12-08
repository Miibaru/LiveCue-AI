"""Worker-only explicit manual speech admission, never a microphone/STT event.

The receipt is history, not a generation permit. A future UI must retain and
display the manual origin rather than present entered text as captured audio.
"""
from dataclasses import dataclass,field
from .engine_session import Snapshot
from .material_presentation import MaterialPresentation
from ..providers.contracts import Cancellation,TranscriptEvent


class ManualSpeechDenied(ValueError):
    def __init__(self):super().__init__('manual_speech_unavailable')


@dataclass(frozen=True)
class ManualSpeechReceipt:
    snapshot:Snapshot=field(repr=False)
    segment_id:str
    revision:int
    origin:str='manual_confirmed'


def admit_manual_speech(workflow,*,expected,cancellation,segment_id,revision,text,
                        expected_revision=None,user_confirmed=False):
    """Final workflow -> session fence, no implicit resume or provider call."""
    if (type(workflow) is not MaterialPresentation or type(expected) is not Snapshot or
            type(cancellation) is not Cancellation or user_confirmed is not True):raise ManualSpeechDenied()
    try:
        with workflow._lock:
            with workflow._session._lock:
                workflow._ready()
                if cancellation.cancelled or expected.closed or workflow._session.snapshot()!=expected:
                    raise ManualSpeechDenied()
                workflow.put_transcript(TranscriptEvent(segment_id,revision,text,is_final=True),
                    expected_revision=expected_revision)
                workflow._manual_speech[segment_id]=workflow._speech[segment_id]
                return ManualSpeechReceipt(workflow._session.snapshot(),segment_id,revision)
    except Exception:raise ManualSpeechDenied() from None
