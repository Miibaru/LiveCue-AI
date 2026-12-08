"""Legacy audited wire vocabulary only; no model paths, discovery or runtime.

Used by injected transcript/grounding ports and historical mobile contracts.
The application selects Groq explicitly and never uses this as a local fallback.
"""
from .engines import STTSettings,LLMSettings
SMALL='2410d022171ca8a97343182f88eec8807a324db9'
BASE='84fbe975a79a8c996fd32c036558f29e2db6670f'
MEDIUM='eddc8397f55af66a5c4e411893e1b21caf187f0b'
E2B='675cff42a74c774d6cb76f76d8eacb49b48c9b93'
# Historical medium identity for wire compatibility, not an app/model selection.
LOCAL_STT=STTSettings(model='whisper-medium',revision=MEDIUM,device='GPU.0')
STT_REVISIONS={'whisper-small':SMALL,'whisper-medium':MEDIUM}
LOCAL_LLM=LLMSettings(model='gemma-4-E2B-qat-q4_0',revision=E2B,device='Vulkan0')
