"""Immutable startup checks and bounded, Korean recovery guidance."""
from dataclasses import dataclass,field

@dataclass(frozen=True)
class MicrophoneCheck:
    name:str='확인 중'
    available:bool|None=None
    code:str|None=None
    capture_mode:str='default'

@dataclass(frozen=True)
class LocalPreparation:
    microphone:MicrophoneCheck=field(default_factory=MicrophoneCheck)
    whisper:str='waiting'
    gemma:str='waiting'
    server:str='waiting'
