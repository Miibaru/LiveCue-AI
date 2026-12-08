"""Versioned, secret-free and independent STT/LLM settings."""

from dataclasses import asdict, dataclass
from enum import StrEnum
import re


class STTEngine(StrEnum):
    OPENVINO_WHISPER = 'openvino_whisper'
    GEMINI_LIVE = 'gemini_live'
    GROQ = 'groq'


class LLMEngine(StrEnum):
    LLAMA_CPP_GEMMA = 'llama_cpp_gemma'
    GEMINI = 'gemini'
    GROQ = 'groq'


GROQ_LLM_MODELS=('openai/gpt-oss-120b','openai/gpt-oss-20b','qwen/qwen3.8-27b')


def identifier(value, maximum=128):
    return type(value) is str and len(value) <= maximum and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]*', value) is not None


@dataclass(frozen=True)
class STTSettings:
    provider: STTEngine = STTEngine.OPENVINO_WHISPER
    model: str = 'whisper-base'
    revision: str = '84fbe975a79a8c996fd32c036558f29e2db6670f'
    device: str = 'GPU.0'

    def __post_init__(self):
        devices = {'CPU', 'GPU.0'} if self.provider is STTEngine.OPENVINO_WHISPER else {'cloud'}
        if (type(self.provider) is not STTEngine or not identifier(self.model)
                or not identifier(self.revision) or type(self.device) is not str or self.device not in devices):
            raise ValueError('Invalid STT settings')


@dataclass(frozen=True)
class LLMSettings:
    provider: LLMEngine = LLMEngine.LLAMA_CPP_GEMMA
    model: str = 'gemma-4-E4B-qat-q4_0'
    revision: str = '4b4a2c1d584be7264f87aac328a1bc739ce81b6c'
    device: str = 'Vulkan0'

    def __post_init__(self):
        devices = {'CPU', 'Vulkan0'} if self.provider is LLMEngine.LLAMA_CPP_GEMMA else {'cloud'}
        model_ok=(type(self.model) is str and self.model in GROQ_LLM_MODELS) if self.provider is LLMEngine.GROQ else identifier(self.model)
        if (type(self.provider) is not LLMEngine or not model_ok
                or not identifier(self.revision) or type(self.device) is not str or self.device not in devices):
            raise ValueError('Invalid LLM settings')


@dataclass(frozen=True)
class EngineSettings:
    stt: STTSettings = STTSettings()
    llm: LLMSettings = LLMSettings()
    schema_version: int = 1

    def __post_init__(self):
        if (type(self.stt) is not STTSettings or type(self.llm) is not LLMSettings
                or type(self.schema_version) is not int or self.schema_version != 1):
            raise ValueError('Invalid engine settings version/types')

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, value):
        # No key/token/URL/account fields are accepted in these settings.
        try:
            if type(value) is not dict or set(value) != {'schema_version', 'stt', 'llm'}:
                raise ValueError
            parsed = []
            for name, settings_type, engine_type in [('stt', STTSettings, STTEngine), ('llm', LLMSettings, LLMEngine)]:
                row = value[name]
                if type(row) is not dict or set(row) != {'provider', 'model', 'revision', 'device'}:
                    raise ValueError
                parsed.append(settings_type(**{**row, 'provider': engine_type(row['provider'])}))
            return cls(*parsed, schema_version=value['schema_version'])
        except (TypeError, ValueError, KeyError):
            raise ValueError('Invalid secret-free engine settings') from None
