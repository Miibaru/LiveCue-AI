"""Fixed synthetic transport exercise. Does NOT parse PDF or execute input.

Run direct base CPython -I -S; after the GO gate, add only the approved app
site-packages path explicitly. No site/.pth startup or inherited user config.
"""
import hashlib
import json
from pathlib import Path
import sys
import time


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in (
            'runtime', 'stall', 'no_read', 'flood', 'malformed', 'trailing', 'failed'):
        return 2
    if sys.stdin.buffer.read(3) != b'GO\n':
        return 2
    mode = sys.argv[1]
    if mode == 'no_read':
        time.sleep(60)
        return 2
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root/'scripts'))
    from pdf_byte_frame import MAX_INPUT, MAX_OUTPUT, read_frame, write_frame
    payload = read_frame(sys.stdin.buffer.read, limit=MAX_INPUT)
    if sys.stdin.buffer.read(1):
        return 2
    if mode == 'stall':
        time.sleep(60)
        return 2
    if mode == 'flood':
        sys.stdout.buffer.write(b'x' * (MAX_OUTPUT+65536))
        return 0
    if mode == 'malformed':
        sys.stdout.buffer.write(b'WRONG!!')
        return 0
    if mode == 'failed':
        # Deliberately secret-shaped test data must not reach audit/errors.
        sys.stderr.buffer.write(b'synthetic-private-content')
        return 7
    site = root/'.venv-app'/'Lib'/'site-packages'
    sys.path.insert(0, str(site))
    import pypdf
    if pypdf.__version__ != '6.21.1' or Path(pypdf.__file__).resolve() != (site/'pypdf/__init__.py').resolve():
        return 2
    raw = json.dumps(dict(mode='synthetic-bytes-only', package='pypdf', version=pypdf.__version__,
        size=len(payload), digest=hashlib.sha256(payload).hexdigest(),
        isolated=sys.flags.isolated, no_site=sys.flags.no_site), separators=(',', ':')).encode('ascii')
    write_frame(sys.stdout.buffer.write, raw, limit=MAX_OUTPUT)
    if mode == 'trailing':
        sys.stdout.buffer.write(b'EXTRA')
    sys.stdout.buffer.flush()
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception:
        # Private payload and third-party exception text never become stderr.
        raise SystemExit(2) from None
