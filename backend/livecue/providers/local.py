"""Marker for audited on-machine engines; the only way to register a non-simulated provider.

A provider must subclass LocalProvider and be placed in LocalEngineRegistry by trusted
composition code. Duck typing (a bare `simulated=False` attribute) is never accepted.
"""

LOCAL_STT_DEVICES = frozenset({'CPU', 'GPU.0'})
LOCAL_LLM_DEVICES = frozenset({'CPU', 'Vulkan0'})


class LocalProvider:
    simulated = False
    local_real = True
