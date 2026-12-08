"""Device capabilities only; never open an input stream or capture audio."""
from .local_capture_mode import _choose_capture
def inspect_microphone(sd,device=None):
    try:info=sd.query_devices(device,'input')
    except Exception:return dict(name='없음',available=False,code='microphone_missing')
    name=info.get('name')
    if type(name) is not str or not name.strip():name='기본 입력 장치'
    name=' '.join(name.split())[:160]
    try:
        channels=min(2,int(info['max_input_channels']));rate=int(info['default_samplerate'])
        if channels<1:return dict(name=name,available=False,code='microphone_missing')
        if rate not in (16000,24000,32000,44100,48000,96000):raise ValueError()
        # Diagnostics report the current capability; the start path owns the cache.
        selection=_choose_capture(sd,device)
        if selection[-1]=='default':sd.check_input_settings(device=device,samplerate=rate,channels=channels,dtype='float32')
    except Exception:return dict(name=name,available=False,code='microphone_unavailable')
    return dict(name=name,available=True,code=None,capture_mode=selection[-1])
