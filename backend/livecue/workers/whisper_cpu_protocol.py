"""Fixed phase grants/events; a packet is not human or SDK activation authority."""
from .stt_stream_protocol import nonce
KINDS={'verified_synthetic':b'VFYS','verified_public':b'VFYP','load_grant':b'LOAD','loaded':b'LDED','generate_grant':b'GENR'}

class CPUPhaseDenied(ValueError):
    def __init__(self):super().__init__('invalid_whisper_cpu_phase')

def phase_packet(kind,instance,binding):
    if (type(kind) is not str or kind not in KINDS or type(binding) is not str or len(binding)!=64
            or any(c not in '0123456789abcdef' for c in binding)):raise CPUPhaseDenied()
    return b'LCW1'+KINDS[kind]+nonce(instance)+binding.encode('ascii')

def require_phase(raw,kind,instance,binding):
    if type(raw) is not bytes or raw!=phase_packet(kind,instance,binding):raise CPUPhaseDenied()
