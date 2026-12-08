"""Fixed synthetic child entry point. Not a general command or inference runner."""
import argparse
import hashlib
import os
from pathlib import Path
import queue
import sys
import threading
import time

# -I deliberately excludes caller PYTHONPATH and user site.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from backend.livecue.workers import process_protocol as hash_protocol
import base64

SDK_PREFIXES = ('openvino', 'openvino_genai', 'openvino_tokenizers', 'llama_cpp', 'google', 'PySide6', 'numpy')
FAULTS = ('none', 'ignore_cancel', 'stall', 'crash', 'bad_instance', 'oversized', 'bad_grounding')


def environment_keys():
    # Windows keys are already upper-case. On POSIX (cloud tests only) the
    # interpreter itself adds LC_CTYPE through PEP 538 locale coercion.
    keys = {key.upper() for key in os.environ}
    if os.name != 'nt': keys.discard('LC_CTYPE')
    return sorted(keys)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--instance', required=True)
    parser.add_argument('--fault', choices=FAULTS, default='none')
    parser.add_argument('--operation', choices=('hash','grounded'), default='hash')
    args = parser.parse_args()
    if os.name == 'nt':
        import msvcrt
        msvcrt.setmode(0, os.O_BINARY)
        msvcrt.setmode(1, os.O_BINARY)

    def audit(event, values):
        if event.startswith('socket.') or event in ('subprocess.Popen', 'os.system', 'os.startfile'):
            raise RuntimeError('synthetic_child_operation_denied')
        if event == 'import' and values[0].split('.')[0] in SDK_PREFIXES:
            raise RuntimeError('synthetic_child_sdk_denied')
    sys.addaudithook(audit)
    protocol=hash_protocol
    if args.operation=='grounded':
        from backend.livecue.workers import grounded_protocol as protocol
        from backend.livecue.workers.grounded_operation import execute
    base = dict(v=1 if args.operation=='hash' else 2, instance=args.instance)
    def send(kind, **values):
        if args.operation=='grounded' and kind=='result':values.setdefault('response',None)
        protocol.write_frame(lambda data: os.write(1, data), dict(base, type=kind, **values))
    send('hello', pid=os.getpid(), mode='synthetic-hash-v1' if args.operation=='hash' else protocol.MODE, sdk_free=not any(
        key.split('.')[0] in SDK_PREFIXES for key in sys.modules), env_keys=environment_keys())
    incoming = queue.Queue(maxsize=2)
    failed = threading.Event()
    def reader():
        try:
            while True:
                msg = protocol.read_frame(lambda size: os.read(0, size))
                if msg['instance'] != args.instance: raise ValueError()
                incoming.put_nowait(msg)
                msg = None
        except Exception:
            failed.set()
    threading.Thread(target=reader, name='SyntheticChildInput', daemon=True).start()
    active = None
    last_sequence = 0
    while not failed.is_set():
        try: msg = incoming.get(timeout=.005)
        except queue.Empty: msg = None
        if msg:
            kind = msg['type']
            if kind == 'stop':
                active = None
                send('stopped')
                return 0
            if kind == 'cancel':
                if active and active['sequence'] == msg['sequence'] and args.fault != 'ignore_cancel':
                    fields = {k: active[k] for k in ('sequence', 'request_id', 'session_id', 'config_revision', 'context_revision', 'epoch')}
                    send('result', **fields, status='cancelled', digest=None, size=0)
                    active = None
                elif msg['sequence'] > last_sequence: return 2
            elif kind == 'job':
                if active or msg['sequence'] <= last_sequence: return 2
                active = msg
                last_sequence = msg['sequence']
                finish = time.monotonic_ns()+msg['delay_ms']*1_000_000
                fields = {k: msg[k] for k in ('sequence', 'request_id', 'session_id', 'config_revision', 'context_revision', 'epoch')}
                send('started', **fields)
                if args.fault == 'crash': os._exit(7)
                if args.fault == 'oversized':
                    os.write(1, (protocol.MAX_FRAME+1).to_bytes(4, 'big'))
                if args.fault in ('stall', 'oversized'):
                    while True: time.sleep(.05)
            else: return 2
        msg = None
        if active:
            now = time.monotonic_ns()
            expired = now >= active['deadline_ns']
            if expired or now >= finish:
                raw = protocol.payload_bytes(active['payload'])
                response = None
                if not expired and args.operation=='grounded':
                    response=execute(raw)
                    if args.fault=='bad_grounding':
                        import json
                        value=json.loads(response)
                        if value['mode']=='presentation':
                            value['transcript_evidence'][0]['quote']='fabricated synthetic evidence'
                        else:value['star'][0]['items'][0]['fact_id']='unregistered-synthetic-fact'
                        response=json.dumps(value,ensure_ascii=False,separators=(',',':')).encode('utf-8')
                        value=None
                expired=expired or time.monotonic_ns()>=active['deadline_ns']
                digest=None if expired else hashlib.sha256(response if response is not None else raw).hexdigest()
                extra={} if args.operation=='hash' else {'response':None if expired else base64.b64encode(response).decode('ascii')}
                if args.fault == 'bad_instance': base['instance'] = '0'*32 if args.instance != '0'*32 else '1'*32
                send('result', **fields, status='expired' if expired else 'completed',
                     digest=digest, size=0 if expired else len(raw), **extra)
                active = None
                raw = None
                response = None
                extra = None
    return 2


if __name__ == '__main__':
    try: code = main()
    except Exception: code = 2
    raise SystemExit(code)
