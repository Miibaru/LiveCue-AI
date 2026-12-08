"""Explicit microphone query/capture child; no model/SDK load or transcription.

No capture starts without user_started=True; EOF/close stops the stream.
"""
import base64,sys,threading,time
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from backend.livecue.workers.local_engine_wire import MAX_LINE,decode,encode,LocalEngineError
from backend.livecue.workers.local_vad import LocalVAD
from backend.livecue.workers.local_input_meter import InputMeter
from backend.livecue.workers.local_capture_mode import open_capture
from backend.livecue.workers.local_audio_clock import capture_positions
from backend.livecue.workers.local_sdk_privacy import no_external_io
sys.addaudithook(no_external_io)
class Child:

    def __init__(self, fake=False):
        self.fake = fake


        self.write_lock = threading.Lock()
        self.capture = None
        self.stop_capture = threading.Event()


    def send(self, kind, request_id, **data):
        with self.write_lock:
            sys.stdout.buffer.write(encode(dict(type=kind, request_id=request_id, fake=self.fake, **data)))
            sys.stdout.buffer.flush()

    def inspect_microphone(self, row):
        if self.fake:
            info = dict(name='합성 마이크', available=True, code=None)
        else:
            from backend.livecue.workers.local_microphone_check import inspect_microphone
            import sounddevice as sd
            info = inspect_microphone(sd, row.get('device'))
        self.send('microphone_info', row['request_id'], **info)

    def capture_start(self, row):
        if row.get('user_started') is not True:
            raise LocalEngineError('microphone_not_started')
        self.capture_stop(None)
        self.stop_capture.clear()
        request = row['request_id']
        device = row.get('device')
        if device is not None and (type(device) is not int or device < 0):
            raise LocalEngineError('invalid_microphone')

        def capture():
            try:
                if self.fake:
                    self.send('mic', request, state='on', level=0.01)
                    self.send('segment', request, start_sample=0, sequence=1, pcm=base64.b64encode(b'\x00\x01' * 16000).decode())
                    self.stop_capture.wait()
                    return
                import sounddevice as sd
                import numpy as np
                vad = LocalVAD()
                sequence = 0
                with open_capture(sd, device, cancelled=self.stop_capture.is_set) as (stream, rate, mode):
                    if self.stop_capture.is_set():
                        return
                    meter = InputMeter(mode)
                    self.send('mic', request, state='on', level=0.0, capture_mode=mode)
                    while not self.stop_capture.is_set():
                        raw, overflow = stream.read(int(rate * 0.05))
                        if overflow:
                            vad.clear()
                            meter.observe((0,), 0, 0, vad.threshold, False, True)
                            self.send('mic', request, state='on', level=0.0, capture_mode=mode, diagnostics=meter.snapshot())
                            continue
                        channel_rms = np.sqrt(np.mean(raw * raw, axis=0)).tolist()
                        mono = raw.mean(axis=1)
                        if rate != 16000:
                            spec = np.fft.rfft(mono)
                            spec[int(len(mono) * 8000 / rate):] = 0
                            mono = np.fft.irfft(spec, len(mono))
                            mono = np.interp(capture_positions(rate), np.arange(len(mono)), mono)
                        level, segment = vad.feed(mono)
                        meter.observe(channel_rms, level, float(np.max(np.abs(mono))), vad.threshold, segment is not None, False)
                        self.send('mic', request, state='on', level=round(level, 6), capture_mode=mode, diagnostics=meter.snapshot())
                        if segment is not None and (not self.stop_capture.is_set()):
                            sequence += 1
                            start, pcm = segment
                            self.send('segment', request, start_sample=start, sequence=sequence, ended_at=time.monotonic() - vad.last_end_delay, pcm=base64.b64encode(pcm).decode())
            except Exception:
                if not self.stop_capture.is_set():
                    self.send('error', request, code='microphone_failed')
        self.capture = threading.Thread(target=capture, name='pc-microphone', daemon=True)
        self.capture.start()

    def capture_stop(self, row):
        self.stop_capture.set()
        if self.capture is not None:
            self.capture.join(2)
            if self.capture.is_alive():
                raise LocalEngineError('microphone_stop_failed')
            self.capture = None
        if row:
            self.send('mic', row['request_id'], state='off', level=0.0)

    def run(self):
        try:
            while True:
                raw = sys.stdin.buffer.readline(MAX_LINE + 1)
                if not raw:
                    return
                request = 'invalid'
                try:
                    row = decode(raw)
                    request = row['request_id']
                    command = row.get('command')
                    if command == 'inspect_microphone':
                        self.inspect_microphone(row)
                    elif command == 'capture_start':
                        self.capture_start(row)
                    elif command == 'capture_stop':
                        self.capture_stop(row)
                    elif command == 'close':
                        self.capture_stop(None)
                        self.send('bye', request)
                        return
                    else:
                        raise LocalEngineError('unknown_command')
                except Exception as error:
                    self.send('error', request, code=error.code if type(error) is LocalEngineError else 'engine_failed')
                    if len(raw) > MAX_LINE:
                        return
        finally:
            self.capture_stop(None)

if __name__=='__main__':Child(fake=sys.argv[1:]==['--fake']).run()
