"""Bounded numeric microphone diagnostics; never retain audio or text."""
import math
FIELDS=('blocks','max_channel_rms','max_mixed_rms','max_peak','last_threshold','above_threshold_blocks','segments','overflows')
def validated_metrics(value):
    if type(value) is not dict:return {}
    row={k:value[k] for k in FIELDS if k in value}
    if len(row)!=len(FIELDS) or any(type(v) not in (int,float) or not math.isfinite(v) or not 0<=v<=1e12 for v in row.values()):return {}
    if 'capture_mode' in value:
        if type(value['capture_mode']) is not str or value['capture_mode'] not in ('raw','default'):return {}
        if type(value.get('silent_warning')) is not int or not 0<=value['silent_warning']<=1e12 or type(value.get('silent_warning_active')) is not bool:return {}
        row.update({k:value[k] for k in ('capture_mode','silent_warning','silent_warning_active')})
    return row
class InputMeter:
    def __init__(self,capture_mode=None):
        self._row=dict.fromkeys(FIELDS,0);self._silent_blocks=0
        if capture_mode is not None:
            if capture_mode not in ('raw','default'):raise ValueError('invalid_capture_mode')
            self._row.update(capture_mode=capture_mode,silent_warning=0,silent_warning_active=False)
    def observe(self,channel_rms,mixed_rms,peak,threshold,emitted,overflow):
        r=self._row;r['blocks']+=1
        r['max_channel_rms']=max(r['max_channel_rms'],*channel_rms)
        r['max_mixed_rms']=max(r['max_mixed_rms'],mixed_rms)
        r['max_peak']=max(r['max_peak'],peak);r['last_threshold']=threshold
        r['above_threshold_blocks']+=int(mixed_rms>threshold)
        r['segments']+=int(emitted);r['overflows']+=int(overflow)
        if 'capture_mode' in r:
            self._silent_blocks=0 if mixed_rms>threshold and not overflow else self._silent_blocks+1
            active=self._silent_blocks>=200  # fixed 50ms capture blocks, ten seconds
            if active and not r['silent_warning_active']:r['silent_warning']+=1
            r['silent_warning_active']=active
    def snapshot(self):return validated_metrics(self._row)
