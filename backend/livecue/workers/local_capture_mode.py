"""Capture selection only. Inject sounddevice; never enumerate at import time."""
from contextlib import contextmanager
import threading,time

RATES=(16000,24000,32000,44100,48000,96000)

class CaptureStopped(RuntimeError):pass

def same_capture_name(left,right):
    if type(left) is not str or type(right) is not str or not left or not right:return False
    if left==right:return True
    shorter,longer=sorted((left,right),key=len)
    return len(shorter)==31 and longer.startswith(shorter)

def _format(info):
    rate=int(info['default_samplerate']);channels=min(2,int(info['max_input_channels']))
    if channels<1 or rate not in RATES:raise ValueError('unsupported_capture_format')
    return rate,channels

def _raw_settings(sd):
    # sounddevice 0.5.5 has no public RAW option. Keep private access here only.
    settings=sd.WasapiSettings()
    settings._streaminfo.version=1
    settings._streaminfo.streamOption=sd._lib.eStreamOptionRaw
    return settings

def default_capture(sd,device):
    rate,channels=_format(sd.query_devices(device,'input'))
    return device,rate,channels,None,'default'

_CACHE={};_CACHE_LOCK=threading.Lock()
# Per-device RAW evidence while this process lives. A device signature change resets the entry.
_RAW_STATE={}

RAW_SLOW_MS=1000.


def _signature(sd):
    devices=sd.query_devices();apis=sd.query_hostapis()
    return (tuple((str(info.get('name')),info.get('hostapi'),info.get('max_input_channels'),info.get('default_samplerate')) for info in devices),
            tuple((str(api.get('name')),api.get('default_input_device')) for api in apis))


def raw_skipped(sd,device=None):
    """True when this device already proved RAW unusable or slower than the default open."""
    key=(id(sd),device)
    with _CACHE_LOCK:entry=_RAW_STATE.get(key)
    if entry is None or entry.get('sd') is not sd:return False
    try:
        if entry.get('signature')!=_signature(sd):
            with _CACHE_LOCK:_RAW_STATE.pop(key,None)
            return False
    except Exception:return False
    return bool(entry.get('skip'))


def _note_raw(sd,device,*,failure=False,raw_ms=None,default_ms=None):
    key=(id(sd),device)
    try:signature=_signature(sd)
    except Exception:signature=None
    with _CACHE_LOCK:
        entry=_RAW_STATE.setdefault(key,{})
        entry['sd']=sd
        entry['signature']=signature
        if raw_ms is not None:entry['raw_ms']=float(raw_ms)
        if default_ms is not None:entry['default_ms']=float(default_ms)
        if failure:entry['skip']=True
        elif (entry.get('raw_ms') is not None and entry.get('default_ms') is not None
                and entry['raw_ms']-entry['default_ms']>=RAW_SLOW_MS):
            # RAW opened, but the default path is at least a second cheaper on this device.
            entry['skip']=True


def reset_raw_state():
    with _CACHE_LOCK:_RAW_STATE.clear()


def choose_capture(sd,device=None,*,allow_raw=True):
    """Reuse a selection until the injected device/host list changes."""
    key=(id(sd),device)
    with _CACHE_LOCK:cached=_CACHE.get(key)
    if cached is not None and cached[0] is sd:
        try:
            if _signature(sd)==cached[1]:
                mode=cached[2][-1]
                if mode=='default' or (mode=='raw' and allow_raw):return cached[2]
        except Exception:pass
    selected=_choose_capture(sd,device,allow_raw)
    try:signature=_signature(sd)
    except Exception:return selected
    with _CACHE_LOCK:
        if len(_CACHE)>=8:_CACHE.clear()
        _CACHE[key]=(sd,signature,selected)
    return selected


def _choose_capture(sd,device=None,allow_raw=True):
    fallback=default_capture(sd,device)
    if not allow_raw:return fallback
    try:
        name=sd.query_devices(device,'input')['name']
        devices=sd.query_devices();apis=sd.query_hostapis()
        wasapi=[i for i,api in enumerate(apis) if 'wasapi' in api['name'].lower()]
        if device is None:
            candidates=[apis[i]['default_input_device'] for i in wasapi if apis[i]['default_input_device']>=0]
        else:
            candidates=[i for i,info in enumerate(devices) if info['hostapi'] in wasapi
                and info['max_input_channels']>0 and same_capture_name(name,info['name'])]
        if len(candidates)!=1:raise ValueError('non_unique_wasapi_input')
        index=candidates[0];info=devices[index]
        if not same_capture_name(name,info['name']):raise ValueError('different_default_input')
        if info['hostapi'] not in wasapi:raise ValueError('not_wasapi')
        rate,channels=_format(info);extra=_raw_settings(sd)
        sd.check_input_settings(device=index,samplerate=rate,channels=channels,dtype='float32',extra_settings=extra)
        return index,rate,channels,extra,'raw'
    except Exception:return fallback

@contextmanager
def open_capture(sd,device=None,*,cancelled=None,timing=None):
    """Open once; retry RAW failures with the default mode and remember the outcome per device."""
    def check_stop():
        if cancelled is not None and cancelled():raise CaptureStopped('capture_stopped')
    def timed_enter(choice):
        index,rate,channels,extra,mode=choice
        if timing is not None:timing.set_stage(mode+'_open')
        options=dict(device=index,samplerate=rate,channels=channels,dtype='float32',blocksize=int(rate*.05))
        if extra is not None:options['extra_settings']=extra
        check_stop();stream=sd.InputStream(**options)
        try:
            check_stop();stream.__enter__();check_stop()
        except Exception:
            stream.close();raise
        return stream
    def attempt_open(choice):
        attempt=time.monotonic()
        try:return timed_enter(choice)
        except CaptureStopped:raise  # a user stop is not a device failure
        except Exception as exc:
            if timing is not None:timing.failed(exc)
            raise
        finally:
            if timing is not None:timing.set(**{choice[-1]+'_open_ms':(time.monotonic()-attempt)*1000})
    check_stop()
    started=time.monotonic()
    if timing is not None:timing.set_stage('select')
    try:
        skip=raw_skipped(sd,device)
        selected=choose_capture(sd,device,allow_raw=not skip)
    except Exception as exc:
        if timing is not None:timing.failed(exc)
        raise
    finally:
        if timing is not None:timing.set(device_select_ms=(time.monotonic()-started)*1000)
    if timing is not None:
        timing.set(raw_skipped=1. if skip or selected[-1]!='raw' else 0.)
    check_stop()
    opened=time.monotonic()
    stream=None
    try:
        attempt=time.monotonic()
        try:
            stream=attempt_open(selected)
            elapsed=(time.monotonic()-attempt)*1000
            if selected[-1]=='raw':_note_raw(sd,device,raw_ms=elapsed)
        except Exception:
            check_stop()
            if selected[-1]!='raw':raise
            raw_ms=(time.monotonic()-attempt)*1000
            if timing is not None:timing.set_stage('select')
            try:selected=default_capture(sd,device)
            except Exception as exc:
                if timing is not None:timing.failed(exc)
                raise
            attempt=time.monotonic()
            stream=attempt_open(selected)
            default_ms=(time.monotonic()-attempt)*1000
            # RAW failed here: the next start on this device skips straight to the default mode.
            _note_raw(sd,device,failure=True,raw_ms=raw_ms,default_ms=default_ms)
    finally:
        if timing is not None:
            timing.set(stream_open_ms=(time.monotonic()-opened)*1000)
            if stream is not None:timing.set_mode(selected[-1])
    try:yield stream,selected[1],selected[-1]
    finally:stream.__exit__(None,None,None)
